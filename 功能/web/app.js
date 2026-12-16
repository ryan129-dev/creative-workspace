'use strict';

const ASSET_PAGE_SIZE = 36;
const PROMPT_PAGE_SIZE = 24;
const GARMENT_TAG = '无模特服装';
const THREE_VIEW_TAG = '三视图';
const UNCATEGORIZED = '待归类';
const ASSET_CATEGORIES = ['人像写真', '人物插画', THREE_VIEW_TAG, GARMENT_TAG, '日常分镜', '其他素材'];
const TAG_SHORTCUTS = [
  ['场景', ['影棚', '居家', '街头', '自然风景', '商业空间', '舞台', '交通场景']],
  ['服装', ['礼服', '旗袍', '针织', '牛仔服饰', '运动装', '穿搭']],
  ['画面', ['角色扮演', '奇幻', '拼贴组图', '平铺穿搭', '近景人像', 'CCD直闪', '妆容']],
  ['来源', ['图片目录导入', '下载导入']],
];

const state = {
  view: 'assets',
  layout: 'list',
  filter: 'all', // all | starred | liked | with_prompt | missing_prompt
  query: '',
  sourceGroup: '',
  category: '',
  selectedTags: new Set(),
  sort: 'newest',
  assets: [],
  assetTotal: 0,
  assetOffset: 0,
  stats: { total: 0, starred: 0, liked: 0, withPrompt: 0 },
  groups: [],
  categoryCounts: {},
  tags: [],
  filterTags: [],
  selectedAssetId: null,
  selectedAsset: null,
  selectedIds: new Set(),
  compareOriginal: false,
  studioRefs: [],
  tryOnReference: null,
  promptUndoStack: [],
  jobs: [],
  stylePresets: [],
};

const byId = (id) => document.getElementById(id);
const all = (sel) => [...document.querySelectorAll(sel)];
const assetCards = new Map();
const assetFlagWrites = new Set();
const assetCategoryWrites = new Set();
let assetListRequest = null;
let assetDetailRequest = null;
let detailReturnCard = null;
let jobsRequest = null;
let jobsTimer = null;
let taskListSignature = '';
const taskView = { status: 'all', kind: 'all', query: '', offset: 0, total: 0, limit: 20 };
let taskSearchTimer = null;
let promptListRequest = null;
let promptOffset = 0;
let selectedPrompt = null;
let editingPrompt = null;
let loadedPromptPage = '';
let promptTaskCounts = '';
const libraryGenerateRequests = new Map();
const librarySelection = new Map();
let librarySelectionGroup = '';
let libraryPageItems = [];
let libraryBatchAction = '';
let draftReview = null;
let savingDrafts = false;
const promptSubmissions = new Set();
const styleSubmissions = new Set();
const styleClickTimes = new Map();
const outfitSubmissions = new Set();
const outfitLabels = { extract: '提取穿搭', 'try-on': '穿上这套衣服' };
const taskCancellations = new Set();
const taskReruns = new Set();
const taskRerunRequests = new Map();
const jobIsActive = job => job.status === 'queued' || job.status === 'running';
const jobIsImage = job => job.mode === 'text2img' || job.mode === 'img2img';
const jobIsRecreate = job => job.params?.presetKind === 'recreate';
const activeStyleJob = (assetId, presetId) => state.jobs.some(job =>
  job.params?.sourceAssetId === assetId && job.params?.stylePreset === presetId
  && jobIsActive(job));

async function loadStylePresets() {
  try {
    const result = await api('/api/style-presets');
    state.stylePresets = result.presets;
    renderStudioPolishReference();
    if (state.selectedAsset) renderAssetDetail();
  } catch (error) { showToast(error.message); }
}

async function submitStyleConversion(asset, preset) {
  const key = `${asset.id}:${preset.id}`;
  const now = Date.now();
  if (now - (styleClickTimes.get(key) || 0) < 1000 || styleSubmissions.has(key) || activeStyleJob(asset.id, preset.id)) return;
  styleClickTimes.set(key, now);
  styleSubmissions.add(key);
  if (state.selectedAssetId === asset.id) renderAssetDetail();
  try {
    const result = await api(`/api/assets/${encodeURIComponent(asset.id)}/style-convert`, {
      method: 'POST', body: { presetId: preset.id },
    });
    state.jobs.unshift({
      id: result.jobId, mode: 'img2img', status: 'queued',
      params: { sourceAssetId: asset.id, stylePreset: preset.id, presetKind: preset.kind },
    });
    loadJobs();
    showToast('已提交图生图任务');
  } catch (error) { showToast(error.message); }
  finally {
    styleSubmissions.delete(key);
    if (state.selectedAssetId === asset.id) renderAssetDetail();
  }
}

function readSession(key) {
  try { return JSON.parse(sessionStorage.getItem(key)); } catch { return null; }
}
function writeSession(key, value) {
  try {
    if (value === null) sessionStorage.removeItem(key);
    else sessionStorage.setItem(key, JSON.stringify(value));
  } catch { /* Keep the in-memory state. */ }
}
function sessionJobIds(key) {
  const ids = readSession(key);
  return new Set(Array.isArray(ids) ? ids : []);
}
function rememberSessionJob(key, jobs, id) {
  jobs.add(id);
  writeSession(key, [...jobs]);
}
const notifiedPartialJobs = sessionJobIds('image-studio.notified-partial-jobs');
const syncedPartialJobs = sessionJobIds('image-studio.synced-partial-jobs');
let assetListError = '';
let retryAssetList = null;
const assetPageObserver = typeof IntersectionObserver === 'function'
  ? new IntersectionObserver((entries) => {
    if (entries.some((entry) => entry.isIntersecting)) loadAssets({ more: true });
  }, { rootMargin: '0px 0px 320px 0px' })
  : null;

let toastTimer = null;
function showToast(msg) {
  const el = byId('toast');
  const viewer = byId('asset-detail');
  if (viewer.open && !viewer.contains(el)) viewer.append(el);
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 3200);
}

async function api(url, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (options.body && typeof options.body !== 'string') {
    headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(options.body);
  }
  const res = await fetch(url, { ...options, headers });
  const text = await res.text();
  let data = {};
  try { data = text ? JSON.parse(text) : {}; } catch { data = { error: text }; }
  if (!res.ok) {
    const error = new Error(data.error || `请求失败 (${res.status})`);
    error.status = res.status;
    throw error;
  }
  return data;
}

function el(tag, text = '', className = '') {
  const node = document.createElement(tag);
  if (text !== '') node.textContent = text;
  if (className) node.className = className;
  return node;
}

function readFileAsDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(new Error('读取本地图片失败'));
    reader.readAsDataURL(file);
  });
}

// ---------------- Navigation ----------------
function switchView(view, updateUrl = true, focusPromptId = null) {
  byId('ai-clarify-panel').hidden = true;
  if (byId('asset-detail').open) {
    closeAssetDetail();
    if (byId('modal-tasks').open) byId('modal-tasks').close();
  }
  state.view = view;
  byId('view-assets').hidden = view !== 'assets';
  byId('view-studio').hidden = view !== 'studio';
  byId('view-prompts').hidden = view !== 'prompts';
  byId('view-builtin-prompts').hidden = view !== 'builtin-prompts';
  if (view === 'prompts' && focusPromptId) document.dispatchEvent(new Event('prompt-queue-requested'));
  if (view === 'prompts') loadPromptPage(promptOffset, focusPromptId || selectedPrompt?.id, false, Boolean(focusPromptId));
  else promptListRequest?.abort();
  if (view === 'builtin-prompts' || (view === 'studio' && !builtinItems.length)) loadBuiltinPrompts();
  const hash = view === 'assets' ? '' : '#' + view;
  if (updateUrl && location.hash !== hash) history.pushState(null, '', location.pathname + location.search + hash);
  for (const btn of all('.nav-btn')) {
    if (btn.dataset.view === view) btn.setAttribute('aria-current', 'page');
    else btn.removeAttribute('aria-current');
  }
}

function followViewHash() {
  const nav = all('.main-nav [data-view]').find(button => '#' + button.dataset.view === location.hash);
  switchView(nav?.dataset.view || 'assets', false);
}

// ---------------- Built-in prompt preview ----------------
let builtinItems = [];
let builtinSelection = '';
let builtinLoading = false;

async function loadBuiltinPrompts() {
  if (builtinLoading) return;
  builtinLoading = true;
  const status = byId('builtin-status');
  status.textContent = '正在读取当前预设…';
  status.hidden = false;
  try {
    const data = await api('/api/builtin-prompts');
    if (!Array.isArray(data.items)) throw new Error('功能目录格式有误');
    builtinItems = data.items;
    renderStudioRecipes();
    byId('builtin-layout').hidden = builtinItems.length === 0;
    if (builtinItems.length) {
      renderBuiltinIndex();
      selectBuiltinPrompt(builtinItems.find(item => item.id === builtinSelection) || builtinItems[0]);
      status.hidden = true;
    } else {
      status.textContent = '当前没有内置提示词。';
    }
  } catch (error) {
    byId('builtin-layout').hidden = true;
    const retry = el('button', '重新加载', 'ghost-btn small');
    retry.type = 'button';
    retry.addEventListener('click', loadBuiltinPrompts);
    status.replaceChildren(el('span', '读取失败：' + error.message), retry);
    if (!builtinItems.length) {
      const studioStatus = byId('studio-recipe-status');
      const again = el('button', '重试', 'ghost-btn small');
      again.type = 'button';
      again.addEventListener('click', loadBuiltinPrompts);
      studioStatus.replaceChildren('功能目录未载入。', again);
      studioStatus.hidden = false;
    }
  } finally {
    builtinLoading = false;
  }
}

function renderBuiltinIndex() {
  const list = byId('builtin-index');
  const select = byId('builtin-select');
  list.replaceChildren();
  select.replaceChildren();
  const groups = new Map();
  for (const item of builtinItems) {
    const group = item.group || '其他功能';
    if (!groups.has(group)) groups.set(group, []);
    groups.get(group).push(item);
  }
  for (const [group, items] of groups) {
    const section = el('section');
    section.append(el('h2', group));
    const options = el('optgroup');
    options.label = group;
    for (const item of items) {
      const button = el('button', item.title, 'builtin-item');
      button.type = 'button';
      button.dataset.builtinItem = item.id;
      button.addEventListener('click', () => selectBuiltinPrompt(item));
      section.append(button);
      options.append(new Option(item.title, item.id));
    }
    select.append(options);
    list.append(section);
  }
}

function selectBuiltinPrompt(item) {
  byId('builtin-title').closest('article').scrollTop = 0;
  builtinSelection = item.id;
  byId('builtin-select').value = item.id;
  for (const button of all('[data-builtin-item]')) {
    button.setAttribute('aria-pressed', String(button.dataset.builtinItem === item.id));
  }
  byId('builtin-title').textContent = item.title;
  byId('builtin-intro').textContent = item.summary || '';
  const choices = byId('builtin-variants');
  choices.replaceChildren();
  if (item.variants?.length > 1) {
    for (const [index, variant] of item.variants.entries()) {
      const button = el('button', variant.label, 'chip');
      button.type = 'button';
      button.addEventListener('click', () => renderBuiltinVariant(variant, index));
      choices.append(button);
    }
  } else if (item.variants?.[0]?.label && item.variants[0].label !== item.title) {
    choices.append(el('span', item.variants[0].label, 'builtin-mode'));
  }
  renderBuiltinVariant(item.variants?.[0], 0);
}

function renderBuiltinVariant(variant, index) {
  const body = byId('builtin-body');
  body.replaceChildren();
  byId('builtin-variants').querySelectorAll('button').forEach((button, i) => {
    button.setAttribute('aria-pressed', String(i === index));
  });
  if (!variant) {
    body.append(el('p', '当前没有可预览的使用方式。', 'muted'));
    return;
  }
  const overview = el('div', '', 'builtin-overview');
  const steps = el('dl', '', 'builtin-steps');
  for (const [label, value] of [['输入', variant.input], ['如何实现', variant.process], ['输出', variant.output]]) {
    if (value) steps.append(el('dt', label), el('dd', value));
  }
  overview.append(steps);
  if (variant.diagram === 'three-view' && !variant.example?.imageUrl) {
    overview.append(byId('builtin-three-view').content.cloneNode(true));
  }
  body.append(overview);
  if (variant.apply) {
    if (['mix', 'create'].includes(variant.apply.view)) {
      const link = el('a', variant.apply.view === 'mix' ? '进入混搭' : '进入创作', 'nav-btn standalone-mix');
      link.href = '/' + variant.apply.view;
      body.append(link);
      return;
    }
    const use = el('button', '在创作台使用', 'primary-btn small builtin-apply');
    use.type = 'button';
    use.addEventListener('click', () => {
      switchView('studio');
      selectStudioMode(variant.apply.mode, variant.apply.recipe);
      byId('studio-prompt').focus();
    });
    body.append(use);
  }
  if (variant.example?.imageUrl) {
    const example = variant.example;
    const section = el('section', '', 'builtin-examples');
    section.append(el('h3', example.note ? '历史配方对照' : '实际生成示例'));
    if (example.note) section.append(el('p', example.note, 'builtin-example-note'));
    const images = el('div', '', 'builtin-images');
    for (const [caption, url] of [['参考图', example.sourceImageUrl], ['生成结果', example.imageUrl]]) {
      if (!url) continue;
      const figure = el('figure');
      figure.append(assetPreview(url, caption + ' · ' + example.title), el('figcaption', caption));
      images.append(figure);
    }
    section.append(images, el('p', example.title, 'muted small-note'));
    body.append(section);
  }
  if (variant.parts?.length) {
    const details = el('details', '', 'builtin-prompt-text');
    details.append(el('summary', '查看提示词全文'));
    for (const part of variant.parts) {
      details.append(el('h3', part.label), el('pre', part.text));
    }
    body.append(details);
  }
}

// ---------------- Auth & Rescan ----------------
async function checkAuth(notify = true) {
  const btn = byId('btn-auth');
  btn.textContent = '检测中...';
  try {
    await api('/api/auth/connect', { method: 'POST', body: {} });
    btn.textContent = 'ChatGPT 已连接';
    btn.classList.add('ok');
    btn.classList.remove('err');
    if (notify) showToast('本机 ChatGPT 授权就绪');
  } catch (err) {
    btn.textContent = '未连接 ChatGPT';
    btn.classList.add('err');
    btn.classList.remove('ok');
    if (notify) showToast(err.message);
  }
}

async function rescanWorkspace() {
  const btn = byId('btn-rescan');
  btn.disabled = true;
  btn.textContent = '扫描中...';
  try {
    const res = await api('/api/assets/import', { method: 'POST', body: {} });
    const summary = `新增 ${res.inserted}，更新 ${res.updated}，已保留 ${res.skipped}`;
    showToast(res.errors ? `${summary}，${res.errors} 项未完成。${res.warnings?.[0] || '请检查文件后重试。'}` : `扫描完成，${summary}`);
    await loadAssets();
  } catch (err) {
    showToast(err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = '扫描工作区';
  }
}

// ---------------- Assets List & Filters ----------------
function assetQuery() {
  const params = new URLSearchParams();
  if (state.query.trim()) params.set('q', state.query.trim());
  if (state.filter === 'starred') params.set('starred', '1');
  if (state.filter === 'liked') params.set('liked', '1');
  if (state.filter === 'with_prompt') params.set('has_prompt', '1');
  if (state.filter === 'missing_prompt') params.set('has_prompt', '0');
  if (state.sourceGroup) params.set('source_group', state.sourceGroup);
  if (state.category) params.set('category', state.category);
  for (const tag of state.selectedTags) params.append('tag', tag);
  params.set('sort', state.sort);
  return params;
}

async function loadAssets({ reset = false, more = false } = {}) {
  if (more && (assetListRequest || assetListError || state.assetOffset >= state.assetTotal)) return;

  assetListRequest?.abort();
  const controller = new AbortController();
  assetListRequest = controller;
  assetListError = '';
  retryAssetList = null;
  renderAssetPager();

  const params = assetQuery();
  const wanted = reset || more ? ASSET_PAGE_SIZE : Math.max(ASSET_PAGE_SIZE, state.assetOffset);
  const items = [];
  let offset = more ? state.assetOffset : 0;
  try {
    let data;
    do {
      params.set('limit', String(Math.min(1000, wanted - items.length)));
      params.set('offset', String(offset));
      data = await api(`/api/assets?${params}`, { signal: controller.signal });
      if (assetListRequest !== controller) return;
      items.push(...data.items);
      offset += data.items.length;
    } while (items.length < wanted && offset < data.total && data.items.length > 0);

    state.assetTotal = data.total;
    state.assetOffset = offset;
    state.stats = data.stats;
    state.groups = data.groups;
    state.tags = data.tags;
    state.filterTags = data.filteredTagCounts
      ? data.tags.map(({ name }) => ({ name, count: data.filteredTagCounts[name] ?? 0 })).filter(tag => tag.count > 0)
      : data.tags.filter(tag => tag.count > 0);
    state.categoryCounts = data.categoryCounts || {};

    if (more) {
      const newItems = items.filter((asset) => !assetCards.has(asset.id));
      state.assets.push(...newItems);
      appendAssetCards(newItems);
      renderStatsAndFilters();
      return;
    }

    state.assets = items;
    renderAssetGrid();
    for (const id of state.selectedIds) {
      if (!assetCards.has(id)) state.selectedIds.delete(id);
    }
    renderStatsAndFilters();

    if (state.selectedAssetId) selectAsset(state.selectedAssetId, false);
  } catch (error) {
    if (assetListRequest !== controller || error.name === 'AbortError') return;
    assetListError = error.message;
    retryAssetList = () => {
      assetListError = '';
      loadAssets({ reset, more });
    };
  } finally {
    if (assetListRequest === controller) {
      assetListRequest = null;
      renderAssetPager();
    }
  }
}

function renderAssetPager() {
  const pager = byId('asset-pager');
  const button = byId('btn-load-more-assets');
  const loading = Boolean(assetListRequest);
  const hasMore = state.assetOffset < state.assetTotal;
  pager.hidden = !loading && !assetListError && !hasMore;
  button.hidden = loading;
  button.textContent = assetListError ? '重试' : '加载更多';
  byId('asset-page-status').textContent = assetListError || (loading ? '正在加载资产…' : '');
  assetPageObserver?.unobserve(pager);
  if (!pager.hidden && !loading && !assetListError) assetPageObserver?.observe(pager);
}

function updateAssetCount() {
  byId('result-summary').textContent = `已加载 ${state.assets.length} / ${state.assetTotal} 项资产`;
}

function toggleAssetTag(tag) {
  if (state.selectedTags.has(tag)) state.selectedTags.delete(tag);
  else state.selectedTags.add(tag);
  renderFilterTags();
  loadAssets({ reset: true });
}

function makeFilterTag(tag, count) {
  const button = el('button', `${tag} (${count})`, 'tag-pill');
  button.type = 'button';
  button.dataset.filterTag = tag;
  button.setAttribute('aria-pressed', String(state.selectedTags.has(tag)));
  return button;
}

function renderTagSearch() {
  const searchKey = value => value.normalize('NFKC').toLocaleLowerCase().replace(/\s+/g, '');
  const term = searchKey(byId('tag-filter-search').value);
  const matches = state.filterTags.filter(({name}) => searchKey(name).includes(term));
  const summary = matches.length ? `共 ${matches.length} 个标签` : '没有匹配的标签';
  byId('tag-filter-count').textContent = state.selectedTags.size ? `${summary} · 已选 ${state.selectedTags.size} 个` : summary;
  const results = byId('tag-filter-results');
  const focusTag = results.contains(document.activeElement) ? document.activeElement.dataset.filterTag : '';
  results.replaceChildren(...matches.map(({name, count}) => makeFilterTag(name, count)));
  if (focusTag) results.querySelector(`[data-filter-tag="${CSS.escape(focusTag)}"]`)?.focus({preventScroll: true});
}

function renderFilterTags() {
  const counts = new Map(state.filterTags.map(({name, count}) => [name, count]));
  byId('tag-filter-row').hidden = !counts.size && !state.selectedTags.size;
  byId('open-tag-filter').textContent = `全部标签 (${counts.size})`;
  const selection = byId('selected-tag-filters');
  const focusTag = selection.contains(document.activeElement) ? document.activeElement.dataset.filterTag : '';
  selection.replaceChildren(...[...state.selectedTags].map(tag => {
    const remove = el('button', `${tag} ×`, 'tag-pill active-tag');
    remove.type = 'button';
    remove.dataset.filterTag = tag;
    remove.setAttribute('aria-label', `清除标签「${tag}」`);
    return remove;
  }));
  if (focusTag) {
    const next = selection.querySelector(`[data-filter-tag="${CSS.escape(focusTag)}"]`) || selection.firstElementChild || byId('open-tag-filter');
    next.focus({preventScroll: true});
  }
  const container = byId('tag-pills');
  const activeTag = container.contains(document.activeElement) ? document.activeElement.dataset.filterTag : '';
  const fragment = document.createDocumentFragment();
  for (const [group, tags] of TAG_SHORTCUTS) {
    const available = tags.filter(tag => counts.has(tag)).slice(0, 4);
    if (!available.length) continue;
    const row = el('div', '', 'tag-shortcuts');
    row.setAttribute('role', 'group');
    row.setAttribute('aria-label', group);
    row.append(el('span', group, 'tag-group-label'));
    for (const tag of available) row.append(makeFilterTag(tag, counts.get(tag)));
    fragment.append(row);
  }
  container.replaceChildren(fragment);
  if (activeTag) container.querySelector(`[data-filter-tag="${CSS.escape(activeTag)}"]`)?.focus({preventScroll: true});
  if (byId('asset-tag-dialog').open) renderTagSearch();
}

function renderStatsAndFilters() {
  byId('nav-asset-count').textContent = state.stats.total;
  byId('stat-total').textContent = state.stats.total;
  byId('stat-starred').textContent = state.stats.starred;
  byId('stat-liked').textContent = state.stats.liked;
  byId('stat-prompt').textContent = state.stats.withPrompt;

  for (const btn of all('#quick-filters .chip')) {
    btn.setAttribute('aria-pressed', String(btn.dataset.filter === state.filter));
  }

  const groupSelect = byId('asset-group');
  const prevGroup = state.sourceGroup;
  groupSelect.replaceChildren(new Option(`全部分组 (${state.stats.total})`, ''));
  for (const g of state.groups) {
    groupSelect.append(new Option(`${g.name} (${g.count})`, g.name));
  }
  groupSelect.value = prevGroup;

  for (const button of all('#asset-categories [data-category]')) {
    const category = button.dataset.category;
    const selected = state.category === category;
    const count = category ? state.categoryCounts[category] ?? 0 : state.stats.total;
    button.hidden = Boolean(category) && !count && !selected;
    button.setAttribute('aria-pressed', String(selected));
    button.querySelector('span').textContent = count;
  }
  const removeCategory = byId('selection-remove-category');
  removeCategory.hidden = !ASSET_CATEGORIES.includes(state.category);
  removeCategory.dataset.tag = state.category;
  removeCategory.textContent = `移出「${state.category}」`;
  renderFilterTags();

  const hasFilters = Boolean(state.query.trim() || state.filter !== 'all' || state.sourceGroup || state.category || state.selectedTags.size);
  byId('btn-clear-filters').hidden = !hasFilters;
  updateAssetCount();
  renderSelectionBar();
}

function renderSelectionBar() {
  const count = state.selectedIds.size;
  byId('selection-bar').hidden = count === 0;
  byId('selection-count').textContent = `已选 ${count} 项`;
  const addGarment = byId('selection-add-garment');
  addGarment.hidden = state.category === GARMENT_TAG;
  addGarment.disabled = !state.assets.some(asset => state.selectedIds.has(asset.id)
    && !asset.tags.includes(GARMENT_TAG) && !assetCategoryWrites.has(asset.id));
  const selectAllBtn = byId('btn-select-all');
  selectAllBtn.disabled = state.assets.length === 0;
  selectAllBtn.textContent = count > 0 && count === state.assets.length ? '取消全选' : '全选已加载';
}

function renderAssetGrid() {
  const grid = byId('asset-grid');
  grid.classList.toggle('list-mode', state.layout === 'list');
  grid.replaceChildren();
  assetCards.clear();
  if (state.assets.length === 0) {
    grid.append(el('div', '没有符合当前筛选条件的资产。', 'panel muted'));
    return;
  }
  appendAssetCards(state.assets);
}

function appendAssetCards(assets) {
  const fragment = document.createDocumentFragment();
  for (const asset of assets) {
    const isChecked = state.selectedIds.has(asset.id);
    const card = el(
      'article',
      '',
      'asset-card' +
        (asset.id === state.selectedAssetId ? ' selected' : '') +
        (isChecked ? ' checked' : ''),
    );
    card.tabIndex = -1;

    const checkWrap = document.createElement('label');
    checkWrap.className = 'card-select-wrap';
    checkWrap.title = '勾选以批量操作';
    checkWrap.addEventListener('click', (e) => e.stopPropagation());
    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    checkbox.checked = isChecked;
    checkbox.addEventListener('change', () => {
      if (checkbox.checked) state.selectedIds.add(asset.id);
      else state.selectedIds.delete(asset.id);
      card.classList.toggle('checked', checkbox.checked);
      renderSelectionBar();
    });
    checkWrap.append(checkbox);

    const thumb = el('button', '', 'card-thumb');
    thumb.type = 'button';
    thumb.setAttribute('aria-label', '查看资产详情：' + asset.title);
    thumb.setAttribute('aria-haspopup', 'dialog');
    const img = document.createElement('img');
    img.alt = asset.title;
    img.loading = 'lazy';
    img.decoding = 'async';
    img.src = assetDisplayUrl(asset);
    thumb.append(img);
    thumb.addEventListener('click', () => {
      thumb.focus({ preventScroll: true });
      detailReturnCard = asset.id;
      selectAsset(asset.id);
    });

    const marks = el('div', '', 'card-quick-marks');
    const starBtn = assetFlagButton(asset, 'starred');
    const likeBtn = assetFlagButton(asset, 'liked');
    marks.append(starBtn, likeBtn);

    const body = el('div', '', 'card-body');
    body.addEventListener('click', () => thumb.click());
    body.append(el('div', asset.title, 'card-title'));

    const sub = el('div', '', 'card-sub');
    sub.append(el('span', asset.sourceGroup, 'group-tag'));
    if (asset.hasPrompt) {
      sub.append(el('span', 'Prompt', 'has-prompt-dot'));
    } else {
      sub.append(el('span', '待补录', 'no-prompt-dot'));
    }
    const likeLabel = el('span', '喜欢', 'group-tag');
    likeLabel.hidden = !asset.liked;
    sub.append(likeLabel);
    for (const t of asset.tags.slice(0, 2)) {
      sub.append(el('span', t, 'group-tag'));
    }
    body.append(sub);

    const previewText = asset.prompt ? asset.prompt : '暂无关联提示词，可用 AI 补充或手动录入。';
    body.append(el('div', previewText, 'card-prompt-preview'));

    card.append(checkWrap, marks, thumb, body);
    assetCards.set(asset.id, { card, checkbox, starred: starBtn, liked: likeBtn, likeLabel });
    fragment.append(card);
  }
  byId('asset-grid').append(fragment);
}

function updateAssetSelection() {
  for (const [id, { card, checkbox }] of assetCards) {
    checkbox.checked = state.selectedIds.has(id);
    card.classList.toggle('checked', checkbox.checked);
  }
  renderSelectionBar();
}

function setAssetFlagButton(button, field, value) {
  const starred = field === 'starred';
  const label = starred ? (button.classList.contains('detail-mark') ? '收藏' : '标星') : '喜欢';
  button.textContent = starred ? (value ? '★' : '☆') : (value ? '♥' : '♡');
  button.classList.toggle('active', value);
  button.title = value ? `取消${label}` : (starred || button.classList.contains('detail-mark') ? label : '打喜欢标签');
  button.setAttribute('aria-pressed', String(value));
  button.setAttribute('aria-label', label);
}

function assetFlagButton(asset, field, detail = false) {
  const button = el('button', '', `mark-btn ${field === 'starred' ? 'star' : 'like'}${detail ? ' detail-mark' : ''}`);
  button.type = 'button';
  button.dataset.assetFlag = field;
  setAssetFlagButton(button, field, asset[field]);
  button.addEventListener('click', (event) => {
    event.stopPropagation();
    toggleAssetFlag(asset.id, field, button.getAttribute('aria-pressed') === 'true');
  });
  return button;
}

function displayAssetFlag(assetId, field, value, previous) {
  const item = state.assets.find(asset => asset.id === assetId);
  if (item) item[field] = value;
  const entry = assetCards.get(assetId);
  if (entry) {
    setAssetFlagButton(entry[field], field, value);
    if (field === 'liked') entry.likeLabel.hidden = !value;
  }
  if (state.selectedAsset?.id === assetId) {
    state.selectedAsset[field] = value;
    const detailButton = byId('asset-detail').querySelector(`[data-asset-flag="${field}"]`);
    if (detailButton) setAssetFlagButton(detailButton, field, value);
  }
  state.stats[field] += Number(value) - Number(previous);
  byId(`stat-${field}`).textContent = state.stats[field];
}

async function toggleAssetFlag(assetId, field, previous) {
  const key = `${assetId}:${field}`;
  if (assetFlagWrites.has(key)) return;
  assetFlagWrites.add(key);
  const value = !previous;
  displayAssetFlag(assetId, field, value, previous);
  try {
    const updated = await api(`/api/assets/${assetId}`, {
      method: 'PATCH',
      body: { [field]: value },
    });
    displayAssetFlag(assetId, field, updated[field], value);
    if (state.sort === 'starred' || state.filter === field || state.selectedTags.has('喜欢') || state.query.trim()) {
      await loadAssets();
    }
  } catch (err) {
    displayAssetFlag(assetId, field, previous, value);
    showToast(err.message);
  } finally {
    assetFlagWrites.delete(key);
  }
}

async function selectAsset(assetId, resetModes = true) {
  assetCards.get(state.selectedAssetId)?.card.classList.remove('selected');
  assetCards.get(assetId)?.card.classList.add('selected');
  state.selectedAssetId = assetId;
  if (resetModes) state.compareOriginal = false;
  assetDetailRequest?.abort();
  const controller = new AbortController();
  assetDetailRequest = controller;
  const dialog = byId('asset-detail');
  const content = byId('asset-detail-content');
  if (!dialog.open) dialog.showModal();
  if (state.selectedAsset?.id !== assetId) {
    state.selectedAsset = null;
    showAssetDetails();
    content.scrollTop = 0;
    content.replaceChildren(el('div', '正在加载资产详情…', 'muted'));
  }
  try {
    const detail = await api(`/api/assets/${assetId}`, { signal: controller.signal });
    if (assetDetailRequest !== controller || state.selectedAssetId !== assetId) return;
    state.selectedAsset = detail;
    renderAssetDetail();
    await loadAssetTasks(assetId, controller.signal);
  } catch (error) {
    if (controller.signal.aborted || state.selectedAssetId !== assetId) return;
    if (error.status === 404 || !state.selectedAsset) {
      state.selectedAsset = null;
      showAssetDetails();
      content.replaceChildren(el('div', error.message, 'job-error'));
    }
    else showToast(error.message);
  } finally {
    if (assetDetailRequest === controller) {
      assetDetailRequest = null;
      updateOutfitAction();
    }
  }
}

function closeAssetDetail() {
  assetDetailRequest?.abort();
  assetDetailRequest = null;
  assetCards.get(state.selectedAssetId)?.card.classList.remove('selected');
  state.selectedAssetId = null;
  state.selectedAsset = null;
  const dialog = byId('asset-detail');
  if (dialog.contains(byId('toast'))) document.body.append(byId('toast'));
  dialog.close();
  if (detailReturnCard && document.activeElement === document.body) {
    assetCards.get(detailReturnCard)?.card.querySelector('.card-thumb').focus({ preventScroll: true });
  }
  detailReturnCard = null;
  showAssetDetails();
  byId('asset-detail-content').replaceChildren();
}

async function handleSelectionAction(action, extra = {}, assetIds = [...state.selectedIds]) {
  if (extra.tag === UNCATEGORIZED) return showToast('移出已有内容分类后，图片会自动出现在「待归类」。');
  const categoryChange = ASSET_CATEGORIES.includes(extra.tag);
  if (categoryChange) assetIds = assetIds.filter(id => !assetCategoryWrites.has(id));
  if (assetIds.length === 0) return;
  if (action === 'delete') {
    const ok = window.confirm(`确认批量删除选中的 ${assetIds.length} 项资产？\n这将移除数据库记录并删除对应图片文件，操作不可撤销。`);
    if (!ok) return;
  }
  try {
    if (categoryChange) {
      for (const id of assetIds) assetCategoryWrites.add(id);
      renderSelectionBar();
      updateOutfitAction();
    }
    const res = await api('/api/assets/selection', {
      method: 'POST',
      body: { action, assetIds, ...extra },
    });
    const feedback = byId('asset-batch-feedback');
    const failed = res.failedIds || [];
    if (extra.tag === THREE_VIEW_TAG && action === 'remove_tag' && state.tryOnReference?.kind === 'asset' &&
        assetIds.includes(state.tryOnReference.assetId) && !failed.includes(state.tryOnReference.assetId)) {
      setTryOnReference(null);
    }
    const unsynced = res.unsyncedIds || [];
    const retryIds = [...new Set([...failed, ...unsynced])];
    feedback.hidden = retryIds.length === 0;
    if (retryIds.length) {
      feedback.querySelector('[role=status]').textContent = [
        failed.length && (failed.length + ' 项操作失败'),
        unsynced.length && (unsynced.length + ' 项已更新，文件尚未同步'),
      ].filter(Boolean).join('，') + '。';
      const retry = byId('asset-batch-retry');
      retry.onclick = async () => {
        retry.disabled = true;
        try { await handleSelectionAction(action, extra, retryIds); }
        finally { retry.disabled = false; }
      };
      for (const id of assetIds) if (!retryIds.includes(id)) state.selectedIds.delete(id);
    }
    if (action === 'delete') {
      if (state.selectedAssetId && res.deletedIds.includes(state.selectedAssetId)) {
        closeAssetDetail();
      }
      const removedIds = [...res.deletedIds, ...(res.missingIds || [])];
      if (state.tryOnReference?.kind === 'asset' && removedIds.includes(state.tryOnReference.assetId)) setTryOnReference(null);
      for (const id of removedIds) state.selectedIds.delete(id);
      showToast(`已删除 ${res.deletedCount} 项资产` + (failed.length ? `，另有 ${failed.length} 项未删除，请重试` : ''));
    } else {
      const msgMap = {
        star: `已批量标星 ${res.updatedCount} 项`,
        unstar: `已取消标星 ${res.updatedCount} 项`,
        like: `已批量标记喜欢 ${res.updatedCount} 项`,
        unlike: `已取消喜欢 ${res.updatedCount} 项`,
        add_tag: categoryChange ? `已将 ${res.updatedCount} 张图片归入${extra.tag}` : `已为 ${res.updatedCount} 项添加标签`,
        remove_tag: `已将 ${res.updatedCount} 项移出「${extra.tag}」`,
      };
      const message = msgMap[action] || `已更新 ${res.updatedCount} 项`;
      showToast(res.missingIds?.length ? `${message}，另有 ${res.missingIds.length} 项已不存在` : message);
    }
    await loadAssets();
  } catch (err) {
    showToast(err.message);
  } finally {
    if (categoryChange) {
      for (const id of assetIds) assetCategoryWrites.delete(id);
      renderSelectionBar();
      updateOutfitAction();
    }
  }
}

async function handleDeleteAsset(asset) {
  const confirmed = window.confirm(`确认删除资产「${asset.title}」？\n这会移除数据库记录并删除对应的资产文件，操作不可撤销。`);
  if (!confirmed) return;
  try {
    await api(`/api/assets/${asset.id}`, { method: 'DELETE' });
    if (state.selectedAssetId === asset.id) closeAssetDetail();
    if (state.tryOnReference?.kind === 'asset' && state.tryOnReference.assetId === asset.id) setTryOnReference(null);
    showToast('已删除资产');
    await loadAssets();
  } catch (err) {
    showToast(err.message);
  }
}

function latestAssetDescription(assetId) {
  return state.jobs.find(job => job.mode === 'ai_describe' && job.assetId === assetId);
}

function assetPromptJob(assetId) {
  const latest = latestAssetDescription(assetId);
  return latest && jobIsActive(latest) ? latest : null;
}

function updateAssetPromptAction() {
  const button = byId('asset-ai-prompt');
  const asset = state.selectedAsset;
  if (!button || !asset) return;
  const job = assetPromptJob(asset.id);
  const submitting = promptSubmissions.has(asset.id);
  if (submitting || job?.status === 'queued') button.textContent = '识图排队中…';
  else if (job?.status === 'running') button.textContent = 'AI 识图中…';
  else button.textContent = 'AI 识图';
  button.disabled = submitting || job?.status === 'queued' || job?.status === 'running';
}

async function submitAiPrompt(asset) {
  const existing = assetPromptJob(asset.id);
  if (existing || promptSubmissions.has(asset.id)) return;
  promptSubmissions.add(asset.id);
  updateAssetPromptAction();
  try {
    const job = await api(`/api/assets/${asset.id}/ai-describe`, {
      method: 'POST',
      body: { async: true, autoSave: true },
    });
    state.jobs = [job, ...state.jobs.filter(item => item.id !== job.id)];
    if (job.status === 'completed') {
      showToast('已保存识图结果');
      loadAssets();
    } else if (job.status === 'queued' || job.status === 'running') {
      showToast('已加入识图队列，完成后自动保存');
    }
    loadJobs();
  } catch (error) {
    showToast(error.message);
  } finally {
    promptSubmissions.delete(asset.id);
    updateAssetPromptAction();
  }
}

function showAssetDetails() {
  const asset = state.selectedAsset;
  byId('asset-detail-title').textContent = asset?.title || '资产详情';
  byId('asset-detail-content').hidden = false;
  byId('asset-zoom-pane').hidden = true;
  byId('asset-zoom-pane').classList.remove('native-size');
  byId('asset-zoom-image').removeAttribute('src');
  byId('asset-detail-scale').hidden = true;
  byId('asset-detail-view').textContent = '放大预览';
  byId('asset-detail-view').hidden = !asset;
}

function zoomDetailImage(url, title) {
  const dialog = byId('asset-detail');
  const pane = byId('asset-zoom-pane');
  const image = byId('asset-zoom-image');
  image.src = url;
  image.alt = title;
  byId('asset-detail-title').textContent = title || '图片预览';
  byId('asset-detail-content').hidden = true;
  byId('asset-detail-view').hidden = !state.selectedAsset;
  byId('asset-detail-view').textContent = '返回详情';
  byId('asset-detail-scale').hidden = false;
  byId('asset-detail-scale').textContent = '原始尺寸';
  byId('asset-detail-scale').setAttribute('aria-pressed', 'false');
  pane.classList.remove('native-size');
  pane.hidden = false;
  if (!dialog.open) dialog.showModal();
  pane.scrollTo(0, 0);
  pane.focus({ preventScroll: true });
}

function openAssetLightbox(url, title) {
  const asset = /^\/api\/assets\/([A-Za-z0-9-]+)\/image(?:\?|$)/.exec(url);
  if (asset) return selectAsset(asset[1]);
  zoomDetailImage(url, title);
}

function assetDisplayUrl(asset) {
  return asset.sha256 ? `${asset.imageUrl}?v=${asset.sha256}` : asset.imageUrl;
}

function assetPreview(imageUrl, title, inDetail = false) {
  const button = el('button', '', 'detail-image-button');
  button.type = 'button';
  button.setAttribute('aria-label', `放大预览：${title}`);
  if (!inDetail) button.setAttribute('aria-haspopup', 'dialog');
  const image = el('img');
  image.src = imageUrl;
  image.alt = title;
  button.append(image);
  button.addEventListener('click', () => {
    if (inDetail) zoomDetailImage(imageUrl, title);
    else openAssetLightbox(imageUrl, title);
  });
  return button;
}

function activeOutfitJob(asset) {
  return state.jobs.find(job => job.params?.sourceAssetId === asset.id
    && job.params.outfitAction === asset.outfitAction && jobIsActive(job)
    && (asset.outfitAction !== 'try-on' || (job.params.modelAssetId || null) === (state.tryOnReference?.assetId || null)));
}

function updateOutfitAction() {
  const asset = state.selectedAsset;
  const button = byId('asset-outfit-action');
  const changingCategory = assetCategoryWrites.has(asset?.id);
  const editor = byId('asset-detail').querySelector('.detail-pickers');
  if (editor && changingCategory) editor.inert = true;
  else if (editor && !editor.dataset.saving) editor.inert = Boolean(assetDetailRequest);
  if (!asset || !button) return;
  const job = activeOutfitJob(asset);
  const submitting = outfitSubmissions.has(asset.id);
  const label = outfitLabels[asset.outfitAction];
  const status = submitting ? '提交中' : jobStatusLabels[job?.status];
  button.textContent = status ? `${label} · ${status}…` : label;
  button.disabled = Boolean(assetDetailRequest || changingCategory || submitting || job);
}

async function submitOutfitAction(asset) {
  if (asset.id !== state.selectedAssetId || assetDetailRequest || assetCategoryWrites.has(asset.id)
    || outfitSubmissions.has(asset.id) || activeOutfitJob(asset)) return;
  outfitSubmissions.add(asset.id);
  updateOutfitAction();
  try {
    const job = await api(`/api/assets/${encodeURIComponent(asset.id)}/outfit`, {
      method: 'POST', body: {action: asset.outfitAction,
        ...(asset.outfitAction === 'try-on' && state.tryOnReference ? {modelAssetId: state.tryOnReference.assetId} : {})},

    });
    applyJobUpdates([job]);
    showToast(`「${outfitLabels[asset.outfitAction]}」已加入任务`);
    loadJobs();
  } catch (error) { showToast(error.message); }
  finally {
    outfitSubmissions.delete(asset.id);
    updateOutfitAction();
  }
}

function assetTagPicker(asset, kind, previous) {
  const category = kind === '分类';
  const valid = name => category ? ASSET_CATEGORIES.includes(name)
    : !ASSET_CATEGORIES.includes(name) && name !== UNCATEGORIZED && name !== '喜欢';
  const selected = new Set(asset.tags.filter(valid));
  const names = category ? ASSET_CATEGORIES : [...new Set([...selected, ...state.tags.map(tag => tag.name).filter(valid)])];
  const picker = el('details', '', 'detail-picker');
  picker.name = 'asset-detail-taxonomy';
  picker.dataset.kind = kind;
  picker.dataset.asset = asset.id;
  const summary = el('summary');
  summary.append(el('strong', kind), el('span', [...selected].join('、') || (category ? UNCATEGORIZED : '未选择')));
  const search = el('input');
  search.type = 'search';
  search.placeholder = '查找标签';
  search.setAttribute('aria-label', search.placeholder);
  const options = el('div', '', 'detail-picker-options');
  options.setAttribute('role','group');
  options.setAttribute('aria-label',kind);
  function renderOptions() {
    const query = search.value.trim().toLocaleLowerCase();
    const rows = [];
    for (const name of names) {
      if (!name.toLocaleLowerCase().includes(query)) continue;
      const row = el('label');
      const check = el('input');
      check.type = 'checkbox';
      check.value = name;
      check.checked = selected.has(name);
      row.append(check, el('span', name));
      rows.push(row);
    }
    options.replaceChildren(...(rows.length ? rows : [el('span', '没有匹配的标签', 'muted small-note')]));
  }
  search.addEventListener('input', renderOptions);
  options.addEventListener('change', async event => {
    const input = event.target;
    if (input.type !== 'checkbox' || state.selectedAssetId !== asset.id) return;
    // Tag deltas preserve other selections made in another view.
    const editor = picker.parentElement;
    editor.dataset.saving = 'true';
    editor.inert = true;
    try {
      await handleSelectionAction(input.checked ? 'add_tag' : 'remove_tag', {tag: input.value}, [asset.id]);
    } finally {
      delete editor.dataset.saving;
      updateOutfitAction();
      if (input.isConnected) input.checked = selected.has(input.value);
    }
  });
  if (!category) picker.append(summary, search, options);
  else picker.append(summary, options);
  if (previous?.open && previous.dataset.asset === asset.id) {
    search.value = previous.querySelector('input[type=search]')?.value || '';
    picker.open = true;
    renderOptions();
    const scroll = previous.querySelector('.detail-picker-options').scrollTop;
    requestAnimationFrame(() => { options.scrollTop = scroll; });
  }
  picker.addEventListener('toggle', () => { if (picker.open && !options.childElementCount) renderOptions(); });
  picker.addEventListener('keydown', event => {
    if (event.key === 'Escape' && picker.open) {
      event.preventDefault();
      picker.open = false;
      summary.focus();
    }
  });
  return picker;
}

function transformAction(control, description, key) {
  const row = el('div', '', 'transform-action');
  const tip = el('span', description, 'transform-tip');
  tip.id = 'transform-tip-' + key;
  tip.setAttribute('role', 'tooltip');
  control.setAttribute('aria-describedby', tip.id);
  const info = el('button', 'ⓘ', 'transform-info');
  info.type = 'button';
  info.setAttribute('aria-label', '查看' + control.textContent + '说明');
  info.setAttribute('aria-describedby', tip.id);
  info.addEventListener('click', () => info.focus());
  row.append(control, info, tip);
  return row;
}

function renderAssetDetail() {
  const asset = state.selectedAsset;
  if (!asset) return;
  const content = byId('asset-detail-content');

  const imageArea = el('div', '', 'detail-image-area');
  const media = el('div', '', 'detail-media');
  if (asset.baseAsset && state.compareOriginal) {
    const compare = el('div', '', 'compare-grid');
    const original = el('div', '', 'compare-box');
    original.append(assetPreview(assetDisplayUrl(asset.baseAsset), asset.baseAsset.title || '参考底图', true), el('span', '参考底图'));
    const current = el('div', '', 'compare-box');
    current.append(assetPreview(assetDisplayUrl(asset), asset.title, true), el('span', '当前成片'));
    compare.append(original, current);
    media.append(compare);
  } else {
    const preview = el('div', '', 'detail-preview');
    preview.append(assetPreview(assetDisplayUrl(asset), asset.title, true));
    media.append(preview);
  }
  const marks = el('div', '', 'detail-marks');
  marks.append(assetFlagButton(asset, 'starred', true), assetFlagButton(asset, 'liked', true));
  media.append(marks);
  imageArea.append(media);
  const imageActions = el('div', '', 'detail-actions');
  const aiPromptBtn = el('button', 'AI 识图', 'ghost-btn small');
  aiPromptBtn.id = 'asset-ai-prompt';
  aiPromptBtn.type = 'button';
  aiPromptBtn.title = '识图完成后自动保存 Prompt';
  aiPromptBtn.addEventListener('click', () => submitAiPrompt(asset));
  imageActions.append(aiPromptBtn);
  if (asset.prompt?.trimStart().startsWith('## ') || asset.params?.descriptionPromptHash) {
    const mix = el('a', '选维度混搭', 'ghost-btn small');
    mix.href = '/mix?asset=' + encodeURIComponent(asset.id);
    imageActions.append(mix);
  }
  if (SpellBoard.supports(asset)) {
    const board = el('button', '施法动效分镜', 'ghost-btn small');
    board.type = 'button';
    board.setAttribute('aria-haspopup', 'dialog');
    board.onclick = () => openSpellBoard(asset, true);
    imageActions.append(board);
  }

  if (asset.baseAsset) {
    const compare = el('button', state.compareOriginal ? '切回单图预览' : '并排对比参考原图', 'ghost-btn small');
    compare.type = 'button';
    compare.id = 'asset-compare';
    compare.setAttribute('aria-pressed', String(state.compareOriginal));
    compare.addEventListener('click', () => {
      state.compareOriginal = !state.compareOriginal;
      renderAssetDetail();
      byId('asset-compare').focus({ preventScroll: true });
    });
    imageArea.append(compare);
  }

  const head = el('div', '', 'detail-meta');
  if (byId('asset-zoom-pane').hidden) {
    byId('asset-detail-title').textContent = asset.title;
    byId('asset-detail-view').hidden = false;
  }
  const dims = asset.width && asset.height ? `${asset.width}×${asset.height}` : '尺寸未知';
  head.append(el('div', `${asset.sourceGroup} · ${dims}`, 'muted small-note'));
  const modelLabel = imageModelLabel(asset.params);
  if (modelLabel) head.append(modelLabel);
  if (asset.params?.textModel) head.append(el('div', `识图模型 · ${asset.params.textModel}`, 'muted small-note'));

  const pickers = el('div', '', 'detail-pickers');
  for (const kind of ['分类', '标签']) {
    const previous = content.querySelector(`.detail-picker[data-kind="${kind}"]`);
    pickers.append(assetTagPicker(asset, kind, previous));
  }

  const generate = el('section', '', 'detail-group');
  const generateActions = el('div', '', 'detail-actions');
  const reusePromptBtn = el('button', '用此 Prompt 生图', 'primary-btn');
  reusePromptBtn.type = 'button';
  reusePromptBtn.disabled = !asset.prompt;
  reusePromptBtn.addEventListener('click', () => {
    useTextInStudio(asset.prompt);
  });
  const copyBtn = el('button', '复制 Prompt', 'ghost-btn small');
  copyBtn.type = 'button';
  copyBtn.disabled = !asset.prompt;
  copyBtn.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(asset.prompt);
      showToast('已复制');
    } catch {
      showToast('复制失败，请检查浏览器的剪贴板权限');
    }
  });
  generateActions.append(reusePromptBtn, copyBtn);
  generate.append(el('h4', '文生图'), generateActions);
  const transform = el('section', '', 'detail-group');
  transform.append(el('h4', '图生图'));
  if (outfitLabels[asset.outfitAction]) {
    const outfitButton = el('button', outfitLabels[asset.outfitAction], 'ghost-btn small');
    outfitButton.id = 'asset-outfit-action';
    outfitButton.type = 'button';
    outfitButton.addEventListener('click', () => submitOutfitAction(asset));
    const tryOn = asset.outfitAction === 'try-on';
    if (tryOn) transform.append(tryOnReferenceControls());
    transform.append(transformAction(outfitButton, tryOn ? '按当前人物参考试穿图中服装。' : '从图中提取人物穿搭，生成独立服装图。', 'outfit'));
  }

  const partialJob = latestAssetDescription(asset.id);
  if (partialJob?.status === 'partial' && !syncedPartialJobs.has(partialJob.id)) {
    const warning = el('div', '已入库，但资产文件同步失败（prompt.txt / meta.json 未更新）', 'job-error');
    const sync = el('button', '重新同步', 'ghost-btn small');
    sync.type = 'button';
    sync.addEventListener('click', async () => {
      sync.disabled = true;
      try {
        await api(`/api/assets/${encodeURIComponent(asset.id)}/sync-bundle`, { method: 'POST' });
        rememberSessionJob('image-studio.synced-partial-jobs', syncedPartialJobs, partialJob.id);
        showToast('资产文件已同步');
        await loadAssets();
        if (state.selectedAssetId === asset.id) await selectAsset(asset.id, false);
      } catch (error) { showToast(error.message); sync.disabled = false; }
    });
    warning.append(sync);
    generate.append(warning);
  }

  for (const preset of state.stylePresets) {
    const busy = styleSubmissions.has(`${asset.id}:${preset.id}`) || activeStyleJob(asset.id, preset.id);
    const button = el('button', busy ? preset.label + ' · 生成中…' : preset.label, 'ghost-btn small');
    button.type = 'button';
    button.disabled = Boolean(busy);
    button.addEventListener('click', () => submitStyleConversion(asset, preset));
    const note = preset.note || preset.prompt.split('\n')[0];
    transform.append(transformAction(button, note + ' 点击后提交一次生成。', preset.id));
  }

  const useAsRefBtn = el('button', '设为图生图参考', 'ghost-btn small');
  useAsRefBtn.type = 'button';
  function useAssetImage(mode, recipe) {
    const previous = recipe || byId('studio-recipe').value;
    switchView('studio');
    selectStudioMode(mode, previous);
    if (!state.studioRefs.some(ref => ref.kind === 'asset' && ref.assetId === asset.id)) {
      addStudioReferences([{ kind: 'asset', assetId: asset.id, label: asset.title, previewUrl: assetDisplayUrl(asset) }]);
    }
  }
  useAsRefBtn.addEventListener('click', () => useAssetImage('image-to-image'));
  transform.append(transformAction(useAsRefBtn, '把当前图片加入创作台的参考图。', 'reference'));

  const footer = el('div', '', 'detail-actions detail-footer');
  const downloadZip = el('a', '打包下载 (.zip)', 'ghost-btn small');
  downloadZip.href = `/api/assets/${asset.id}/bundle`;
  const reveal = el('button', '在访达中显示', 'ghost-btn small');
  reveal.type = 'button';
  reveal.addEventListener('click', async () => {
    reveal.disabled = true;
    try {
      await api(`/api/assets/${encodeURIComponent(asset.id)}/reveal`, { method: 'POST' });
    } catch (error) { showToast(error.message); }
    finally { reveal.disabled = false; }
  });
  const deleteBtn = el('button', '删除资产', 'danger-btn small');
  deleteBtn.type = 'button';
  deleteBtn.addEventListener('click', () => handleDeleteAsset(asset));
  footer.append(downloadZip, reveal, deleteBtn);

  const settings = el('div', '', 'detail-settings');
  settings.append(head, imageActions, pickers);
  if (state.view === 'assets' && !byId('modal-tasks').open) {
    const favorites = el('details', '', 'detail-materials');
    favorites.open = Boolean(content.querySelector('.detail-materials[open]'));
    favorites.append(el('summary', '收藏文字素材'), TextModels.assetFavorites(asset));
    settings.append(favorites);
  }
  settings.append(generate, transform, footer);
  const previousScroll = content.querySelector('.detail-settings')?.scrollTop || 0;
  content.replaceChildren(imageArea, settings);
  settings.scrollTop = previousScroll;
  updateAssetPromptAction();
  updateOutfitAction();
}

// ---------------- Creation workbench ----------------
const studioSelections = new Map();
const studioResults = new Map();
let studioBusy = false;
const studioDraftStorage = 'image-studio.pending-draft-job';
let studioDraft = readSession(studioDraftStorage);

const studioMode = () => byId('studio-mode').value;
const studioHasImageInput = () => studioMode().startsWith('image-');
const studioMakesImage = () => studioMode().endsWith('-image');

function studioRecipes(mode) {
  const options = new Map();
  for (const item of builtinItems) {
    const recipes = new Set(item.variants.map(v => v.apply?.recipe).filter(Boolean));
    for (const variant of item.variants) {
      if (variant.apply?.mode !== mode || ['prompts', 'mix', 'create'].includes(variant.apply.view) || options.has(variant.apply.recipe)) continue;
      const label = recipes.size > 1 ? item.title + ' · ' + variant.label : item.title;
      options.set(variant.apply.recipe, label);
    }
  }
  return options;
}

function selectStudioMode(mode, recipe) {
  byId('ai-clarify-panel').hidden = true;
  byId('studio-mode').value = mode;
  if (recipe && studioRecipes(mode).has(recipe)) studioSelections.set(mode, recipe);
  renderStudioRecipes();
}

function renderStudioRecipes() {
  const mode = studioMode();
  const select = byId('studio-recipe');
  const options = studioRecipes(mode);
  const preferred = studioSelections.get(mode);
  const defaultRecipe = studioMakesImage() ? 'basic-image' : 'basic-text';
  select.replaceChildren(...Array.from(options, ([value, label]) => new Option(label, value)));
  select.disabled = options.size === 0;
  select.value = options.has(preferred) ? preferred : options.has(defaultRecipe) ? defaultRecipe : options.keys().next().value || '';
  const status = byId('studio-recipe-status');
  status.hidden = Boolean(select.value);
  if (!status.hidden) status.textContent = builtinItems.length ? '当前类型没有可用功能。' : '正在读取功能目录…';
  renderStudioRefs();
}

function studioReferenceLimit(mode, recipe) {
  if ((mode === 'image-to-image' && recipe !== 'basic-image') || recipe === 'describe') return 1;
  return 3;
}

function activeStudioRefs() {
  return studioHasImageInput()
    ? state.studioRefs.map(({ kind, assetId, dataUrl, name }) => ({ kind, assetId, dataUrl, name }))
    : [];
}

function studioPolishStyle() {
  const recipe = byId('studio-recipe').value;
  return state.stylePresets.find(p => p.studioStyle && p.id === recipe && p.module !== 'ccd');
}

function renderStudioPolishReference() {
  const style = studioPolishStyle();
  const label = byId('studio-polish-style');
  label.textContent = style ? '随当前画风 · ' + style.label : '';
  label.hidden = !style;
  byId('studio-prompt-module').hidden = Boolean(style);
}

function addStudioReferences(refs) {
  if (!refs.length) return;
  const nextMode = studioMakesImage() ? 'image-to-image' : 'image-to-text';
  const recipe = byId('studio-recipe').value;
  const options = studioRecipes(nextMode);
  const chosen = options.has(recipe) ? recipe : (studioMakesImage() ? 'basic-image' : 'basic-text');
  const limit = studioReferenceLimit(nextMode, chosen);
  if (refs.length + state.studioRefs.length > limit) return showToast('当前功能最多使用 ' + limit + ' 张参考图，请重新选择。');
  state.studioRefs.push(...refs);
  selectStudioMode(nextMode, chosen);
}

function renderStudioControls() {
  const mode = studioMode();
  const recipe = byId('studio-recipe').value;
  const imageInput = studioHasImageInput();
  const imageOutput = studioMakesImage();
  const referenceField = byId('studio-try-on-reference');
  referenceField.hidden = recipe !== 'outfit-try-on';
  if (!referenceField.hidden) referenceField.replaceChildren(tryOnReferenceControls());
  const limit = studioReferenceLimit(mode, recipe);
  const n = state.studioRefs.length;
  byId('studio-resolution-field').hidden = mode !== 'image-to-image';
  const countField = byId('studio-count-field');
  countField.hidden = recipe !== 'prompt-drafts';
  const labels = {
    'manual-caption-xiaohongshu': ['素材标题', '每行一个标题，按发布顺序填写。'],
    'manual-caption-douyin': ['素材标题', '每行一个标题，按发布顺序填写。'],
    'prompt-drafts': ['创作要求', '输入主题和对提示词的要求。'],
    describe: ['识图侧重点（可选）', '例如：着重描述衣料、剪裁和颜色。'],
    polish: ['想表达的原话', '用自己的话写下想法，也可以指出哪里没说清或前后矛盾。'],
  };
  const [label, placeholder] = labels[recipe] || (imageOutput && imageInput && recipe && recipe !== 'basic-image'
    ? ['补充要求（可选）', '可直接按配方生成，也可以补充这次的具体要求。']
    : imageOutput ? ['主体与生成要求', '输入主体、场景或完整提示词。'] : ['输入内容', imageInput ? '输入希望根据图片回答的问题。' : '输入正文和你希望完成的任务。']);
  byId('studio-input-label').textContent = label;
  byId('studio-prompt').placeholder = placeholder;
  byId('studio-polish-controls').hidden = !imageOutput;
  renderStudioPolishReference();
  byId('studio-reference-section').hidden = recipe === 'polish';
  byId('studio-ref-label').textContent = imageInput
    ? (recipe === 'outfit-try-on' ? '服装参考图（1 张）' : limit === 1 ? '参考图（1 张）' : '参考图（1–3 张）')
    : n ? '已保留 ' + n + ' 张参考图 · 本次仅发送文字' : '添加参考图可切换至' + (imageOutput ? '图生图' : '图生文');
  const submit = byId('btn-submit-job');
  const busy = studioBusy || (recipe === 'prompt-drafts' && Boolean(studioDraft));
  submit.disabled = busy || !recipe || byId('studio-upload-ref').disabled;
  submit.textContent = busy ? '处理中…' : imageOutput ? '开始生图' : '生成文字';
  const result = studioResults.get(mode + '/' + recipe);
  byId('studio-text-result').hidden = imageOutput || !result;
  byId('studio-mix-result').hidden = recipe !== 'describe' || !result?.parts;
  byId('studio-mix-result').disabled = busy;
  byId('studio-result-body').textContent = result?.text || '';
  byId('studio-result-notes').replaceChildren(...polishNotes(recipe === 'polish' ? result : null));
}

function renderStudioRefs() {
  const list = byId('studio-refs-list');
  list.replaceChildren();
  state.studioRefs.forEach((ref, idx) => {
    const item = el('div', '', 'ref-item');
    const img = document.createElement('img');
    img.src = ref.previewUrl;
    const foot = el('div', '', 'ref-item-foot');
    foot.append(el('span', ref.label || `参考 ${idx + 1}`));
    const rm = el('button', '移除', 'link-btn small');
    rm.type = 'button';
    rm.addEventListener('click', () => {
      state.studioRefs.splice(idx, 1);
      renderStudioRefs();
    });
    foot.append(rm);
    item.append(img, foot);
    list.append(item);
  });

  renderStudioControls();
}

function polishNotes(result) {
  if (!result) return [];
  const notes = [];
  if (result.unchanged) notes.push(el('p', '与原文一致', 'muted small-note'));
  if (result.question) notes.push(el('p', '待确认 · ' + result.question, 'small-note'));
  for (const assumption of result.assumptions || []) {
    notes.push(el('p', '暂定处理 · ' + assumption, 'muted small-note'));
  }
  for (const change of result.changes || []) {
    if (change.reason) notes.push(el('p', '改动理由 · ' + change.reason, 'muted small-note'));
  }
  return notes;
}

async function runPromptAssist() {
  const promptEl = byId('studio-prompt');
  const draft = promptEl.value;
  if (!draft.trim()) {
    promptEl.focus();
    showToast('请先输入要润色的文字。');
    return;
  }
  const activeBtn = byId('btn-ai-enhance');
  const moduleSelect = byId('studio-prompt-module');
  const style = studioPolishStyle();
  const panel = byId('ai-clarify-panel');
  panel.hidden = true;
  activeBtn.disabled = moduleSelect.disabled = true;
  const oldLabel = activeBtn.textContent;
  activeBtn.textContent = 'AI 润色中…';
  try {
    const res = await api('/api/prompt/assist', { method: 'POST', body: {
      action: 'polish', prompt: draft,
      module: style?.module ?? moduleSelect.value,
    }});
    const content = byId('clarify-content');
    content.replaceChildren(el('p', res.clarifiedPrompt, 'polished-prompt'), ...polishNotes(res));
    const apply = byId('clarify-apply');
    apply.hidden = res.unchanged;
    apply.onclick = () => {
      if (promptEl.value !== draft) return showToast('草稿已更改，请重新润色。');
      state.promptUndoStack.push(draft);
      promptEl.value = res.clarifiedPrompt;
      byId('btn-undo-prompt').hidden = false;
      panel.hidden = true;
    };
    byId('clarify-keep').onclick = () => { panel.hidden = true; };
    panel.hidden = false;
  } catch (err) {
    showToast(err.message);
  } finally {
    activeBtn.disabled = false;
    moduleSelect.disabled = false;
    activeBtn.textContent = oldLabel;
    loadJobs();
  }
}

// A lost acknowledgement is resolved by reading the same ID before submitting it again.
async function waitForRegisteredJob(requestId, register, lookup, submit) {
  let delay = 1000;
  for (;;) {
    let job;
    try {
      const signal = AbortSignal.timeout(20000);
      job = await (submit ? register : lookup)(signal);
    } catch (error) {
      if (!submit && error.status === 404) {
        submit = true;
        continue;
      }
      if (error.status >= 400 && error.status < 500 && ![408, 429].includes(error.status)) throw error;
      submit = false;
      await new Promise(resolve => setTimeout(resolve, delay));
      delay = Math.min(delay * 2, 10000);
      continue;
    }
    if ((job.requestId || job.id) !== requestId) throw new Error('工作台返回了其他批次的编号');
    if (!['queued', 'running'].includes(job.status)) return job;
    submit = false;
    await new Promise(resolve => setTimeout(resolve, delay));
    delay = Math.min(delay + 500, 4000);
  }
}

async function runStudioDrafts(body, submit) {
  studioDraft = body;
  writeSession(studioDraftStorage, body);
  renderStudioControls();
  try {
    const job = await waitForRegisteredJob(body.requestId, async signal => {
      const created = await api('/api/prompts/draft-jobs', {method: 'POST', body, signal});
      // The registration receipt omits draft bodies, even when replaying a finished job.
      return {...created, status: 'queued'};
    }, signal => api('/api/jobs/' + encodeURIComponent(body.requestId), {signal}), submit);
    if (!['partial', 'completed'].includes(job.status)) throw new Error(job.error || '提示词草稿任务已结束');
    const {drafts, count} = job.params;
    let text = drafts.map(item => item.title + '\n' + item.prompt).join('\n\n');
    if (job.status === 'partial') text += '\n\n已生成 ' + drafts.length + '/' + count + ' 条。' + (job.error || '');
    studioResults.set('text-to-text/prompt-drafts', {text});
    showToast('已生成 ' + drafts.length + ' 条草稿，可在任务中心查看');
  } catch (error) {
    showToast(error.message);
  } finally {
    studioDraft = null;
    writeSession(studioDraftStorage, null);
    renderStudioControls();
    loadJobs();
  }
}

// Keep the request ID through a lost response without writing images or prompts to storage.
const imageSubmissionKey = 'image-studio.pending-image';
const pendingImages = new Map();
async function registerStudioImage(payload, storageKey = imageSubmissionKey) {
  const bytes = new TextEncoder().encode(JSON.stringify(payload));
  const digest = await crypto.subtle.digest('SHA-256', bytes);
  const fingerprint = Array.from(new Uint8Array(digest), v => v.toString(16).padStart(2, '0')).join('');
  let pending = pendingImages.get(storageKey) || readSession(storageKey);
  if (pending?.fingerprint !== fingerprint || !pending.requestId) {
    pending = {fingerprint, requestId: crypto.randomUUID()};
    writeSession(storageKey, pending);
  }
  pendingImages.set(storageKey, pending);
  const {requestId} = pending;
  function forget() {
    if (pendingImages.get(storageKey)?.requestId !== requestId) return;
    pendingImages.delete(storageKey);
    writeSession(storageKey, null);
  }
  let job;
  try {
    job = await api('/api/jobs', {method: 'POST', body: {...payload, requestId}, signal: AbortSignal.timeout(30000)});
    if (job.id !== requestId) throw new Error('未能核对提交编号');
  } catch (error) {
    if (error.status >= 400 && error.status < 500 && ![408, 429].includes(error.status)) {
      forget();
      throw error;
    }
    // A timed-out POST may already be running. Check the receipt before allowing a retry.
    try {
      job = await api('/api/jobs/' + encodeURIComponent(requestId), {signal: AbortSignal.timeout(5000)});
      if (job.id !== requestId) throw new Error();
    } catch {
      throw new Error('尚未确认任务是否登记。可按原内容再次提交，工作台会核对同一编号。' + error.message);
    }
  }
  forget();
  return job;
}

async function submitCurrentJob() {
  if (studioBusy || byId('studio-upload-ref').disabled) return;
  const prompt = byId('studio-prompt').value;
  const recipe = byId('studio-recipe').value;
  if (!recipe) return;
  const inputMode = studioMode();
  const references = activeStudioRefs();
  const referenceTitle = state.studioRefs[0]?.label;
  const limit = studioReferenceLimit(inputMode, recipe);
  if (studioHasImageInput() && (!references.length || references.length > limit)) {
    return showToast(limit === 1 ? '此功能需要一张参考图。' : '此功能需要 1–3 张参考图。');
  }
  const optional = studioHasImageInput() && ((studioMakesImage() && recipe !== 'basic-image') || recipe === 'describe');
  if (!optional && !prompt.trim()) {
    byId('studio-prompt').focus();
    return showToast('请先填写' + byId('studio-input-label').textContent + '。');
  }
  const payload = { recipe, inputMode, prompt, references };
  if (recipe === 'outfit-try-on' && state.tryOnReference) payload.modelAssetId = state.tryOnReference.assetId;
  if (inputMode === 'image-to-image' && byId('studio-resolution').value) {
    payload.outputResolution = byId('studio-resolution').value;
  }
  if (recipe === 'prompt-drafts') {
    const count = byId('studio-count').valueAsNumber;
    if (!Number.isInteger(count) || count < 1 || count > 10) return showToast('提示词条数须为 1–10。');
    if (studioDraft) return;
    return runStudioDrafts({brief: prompt, count, requestId: crypto.randomUUID()}, true);
  }
  studioBusy = true;
  renderStudioControls();
  try {
    if (inputMode.endsWith('-image')) {
      const job = await registerStudioImage(payload);
      state.jobs = [job, ...state.jobs.filter(item => item.id !== job.id)];
      showToast(jobIsActive(job) ? '已提交生图任务，完成后自动保存到资产库' : '任务已有结果，请在任务中心查看');
      await loadJobs();
    } else {
      const result = await api('/api/studio/text', { method: 'POST', body: payload });
      if (recipe === 'describe') result.title = referenceTitle || '识图结果';
      studioResults.set(inputMode + '/' + recipe, result);
      showToast('文字已生成');
    }
  } catch (err) {
    showToast(err.message);
  } finally {
    studioBusy = false;
    renderStudioControls();
  }
}

function applyJobUpdates(items) {
  const known = new Map(state.jobs.map(job => [job.id, job]));
  const before = latestAssetDescription(state.selectedAssetId);
  const updated = [];
  const finished = [];
  let detailChanged = false;
  for (const job of items) {
    const old = known.get(job.id);
    if (old?.updatedAt && job.updatedAt && old.updatedAt > job.updatedAt) continue;
    if (old && !jobIsActive(old) && jobIsActive(job)) continue;
    known.delete(job.id);
    updated.push(job);
    if (old && jobIsActive(old) && !jobIsActive(job)) finished.push(job);
    if (job.status === old?.status) continue;
    if (job.params?.stylePreset && job.params.sourceAssetId === state.selectedAssetId) detailChanged = true;
  }
  state.jobs = [...updated, ...known.values()].sort((a, b) => (b.createdAt || '').localeCompare(a.createdAt || ''));
  state.jobs = state.jobs.filter((job, i) => i < 180 || jobIsActive(job));
  const after = latestAssetDescription(state.selectedAssetId);
  if ((before?.status === 'partial' || after?.status === 'partial') &&
      (before?.id !== after?.id || before?.status !== after?.status)) detailChanged = true;
  if (state.selectedAsset && detailChanged) renderAssetDetail();
  updateAssetPromptAction();
  updateOutfitAction();

  const partial = finished.filter(job => job.mode === 'ai_describe' && job.status === 'partial' && !notifiedPartialJobs.has(job.id));
  const outfit = finished.find(job => outfitLabels[job.params?.outfitAction]);
  for (const job of partial) rememberSessionJob('image-studio.notified-partial-jobs', notifiedPartialJobs, job.id);
  if (partial.length) showToast('已入库，但文件同步失败，请在资产详情重新同步');
  else if (finished.some(job => job.mode === 'ai_describe' && job.status === 'completed')) showToast('已保存识图结果');
  else if (finished.some(job => job.mode === 'ai_describe' && job.status === 'failed')) showToast('AI 识图失败，详情见任务');
  else if (finished.some(job => job.mode === 'prompt_drafts' && job.status === 'partial')) showToast('部分提示词草稿已生成，可在任务中心查看');
  else if (finished.some(job => job.mode === 'prompt_drafts' && job.status === 'completed')) showToast('提示词草稿已生成，可在任务中心查看');
  else if (finished.some(job => job.mode === 'prompt_drafts' && job.status === 'failed')) showToast('提示词生成失败，可在任务中心重试');
  else if (finished.some(job => job.mode === 'mix_refine' && job.status === 'completed')) showToast('混搭创作完成，已加入待拍');
  else if (finished.some(job => job.mode === 'mix_refine' && job.status === 'failed')) showToast('混搭创作失败，详情见任务中心');
  else if (finished.some(job => job.mode === 'portrait_create' && job.status === 'completed')) showToast('人像创作完成，已加入待拍');
  else if (finished.some(job => job.mode === 'portrait_create' && job.status === 'failed')) showToast('人像创作未完成，详情见任务中心');
  else if (outfit) showToast(`${outfitLabels[outfit.params.outfitAction]} · ${jobStatusLabels[outfit.status] || outfit.status}`);
  else if (finished.some(job => jobIsRecreate(job) && job.status === 'completed')) showToast('重画完成');
  else if (finished.some(job => jobIsRecreate(job) && job.status === 'failed')) showToast('重画失败，详情见任务');
  else if (finished.some(job => job.params?.stylePreset && job.status === 'completed')) showToast('风格转换完成');
  else if (finished.some(job => job.params?.stylePreset && job.status === 'failed')) showToast('图生图失败，详情见任务');
  if (finished.some(job => !['prompt_drafts', 'mix_refine', 'portrait_create'].includes(job.mode) && (job.status === 'completed' || job.status === 'partial'))) loadAssets();
  if (state.view === 'prompts' && finished.some(job => job.mode === 'portrait_create' && job.status === 'completed')) {
    loadPromptPage(promptOffset, selectedPrompt?.id, true);
  }
}

async function loadAssetTasks(assetId, signal) {
  try {
    const { items } = await api(`/api/jobs?assetId=${encodeURIComponent(assetId)}`, { signal });
    if (state.selectedAssetId !== assetId || signal.aborted) return;
    applyJobUpdates(items);
  } catch {
    // The asset remains usable if its task state is temporarily unavailable.
  }
}

function renderTaskSummary(counts) {
  const badge = byId('nav-job-count');
  const active = counts.running + counts.queued;
  badge.textContent = active;
  badge.hidden = active === 0;
  if (!badge.hidden) badge.setAttribute('aria-label', `进行中或排队 ${active} 项`);
  const values = { total: counts.total, active, attention: counts.failed + counts.partial + counts.unknown, completed: counts.completed };
  for (const cell of all('[data-task-stat]')) cell.textContent = values[cell.dataset.taskStat];
}

function refreshTaskView() {
  taskListSignature = '';
  byId('tasks-status').textContent = '正在加载任务…';
  byId('tasks-list').replaceChildren();
  byId('tasks-range').textContent = '';
  byId('tasks-page').textContent = '';
  byId('tasks-prev').disabled = byId('tasks-next').disabled = true;
  loadJobs();
}

async function loadJobs() {
  clearTimeout(jobsTimer);
  jobsRequest?.abort();
  const controller = new AbortController();
  jobsRequest = controller;
  const options = { signal: controller.signal };
  const open = byId('modal-tasks').open;
  try {
    const summary = api('/api/tasks/summary', options);
    const params = new URLSearchParams({ status: taskView.status, kind: taskView.kind, q: taskView.query,
      offset: String(taskView.offset), limit: String(taskView.limit) });
    const current = open ? api(`/api/tasks?${params}`, options) : Promise.allSettled(
      state.jobs.filter(jobIsActive).map(job => api(`/api/jobs/${encodeURIComponent(job.id)}`, options)),
    );
    const [summaryResult, currentResult] = await Promise.allSettled([summary, current]);
    if (jobsRequest !== controller) return;
    if (summaryResult.status === 'fulfilled') {
      const summary = summaryResult.value;
      renderTaskSummary(summary.counts);
      const counts = JSON.stringify([summary.byKind?.image || summary.counts, summary.byKind?.text?.completed]);
      if (state.view === 'prompts' && counts !== promptTaskCounts && !promptListRequest) {
        promptTaskCounts = counts;
        loadPromptPage(promptOffset, selectedPrompt?.id, true);
      }
    }
    if (currentResult.status === 'fulfilled') {
      const items = open ? currentResult.value.items : currentResult.value
        .filter(result => result.status === 'fulfilled').map(result => result.value);
      applyJobUpdates(items);
      if (open) {
        taskView.total = currentResult.value.total;
        if (taskView.offset > 0 && taskView.offset >= taskView.total) {
          taskView.offset = Math.max(0, Math.ceil(taskView.total / taskView.limit) - 1) * taskView.limit;
          loadJobs();
          return;
        }
        renderJobs(items);
      }
    }
    if (open) {
      byId('tasks-status').textContent = [summaryResult, currentResult].some(result => result.status === 'rejected')
        ? '部分任务暂时无法加载，稍后自动重试。' : '';
    }
  } finally {
    if (jobsRequest === controller) {
      jobsRequest = null;
      jobsTimer = setTimeout(loadJobs, byId('modal-tasks').open ? 2500 : 5000);
    }
  }
}

async function rerunTask(job, button) {
  if (taskReruns.has(job.id)) return;
  taskReruns.add(job.id);
  button.disabled = true;
  button.textContent = '提交中…';
  try {
    if (!taskRerunRequests.has(job.id)) taskRerunRequests.set(job.id, crypto.randomUUID());
    const nextJob = await api(`/api/jobs/${job.id}/regenerate`, {
      method: 'POST', body: {requestId: taskRerunRequests.get(job.id), outputCount: 1},
    });
    taskRerunRequests.delete(job.id);
    state.jobs = [nextJob, ...state.jobs.filter(item => item.id !== nextJob.id)];
    showToast('已提交重跑任务');
  } catch (error) { showToast(error.message); }
  finally {
    taskReruns.delete(job.id);
    button.disabled = false;
    button.textContent = '重跑';
    taskListSignature = '';
    await loadJobs();
  }
}

const jobStatusLabels = {
  queued: '排队', running: '进行中', completed: '完成', partial: '部分完成',
  failed: '失败', unknown: '待核对', cancelled: '已取消', discarded: '已丢弃',
};
const jobModeLabels = { text2img: '文生图', img2img: '图生图', ai_describe: 'AI 识图', clarify: '澄清', prompt_drafts: 'AI 提示词', mix_refine: '混搭创作', portrait_create: '人像创作' };
const taskTime = new Intl.DateTimeFormat('zh-CN', {
  year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
});

function taskAction(label, action, handler) {
  const button = el('button', label, 'link-btn small');
  button.type = 'button';
  button.dataset.taskAction = action;
  button.addEventListener('click', handler);
  return button;
}

async function locateTaskAsset(assetId) {
  byId('modal-tasks').close();
  switchView('assets');
  await selectAsset(assetId);
  if (!window.matchMedia('(max-width: 1080px)').matches) {
    assetCards.get(assetId)?.card.scrollIntoView({ block: 'nearest' });
  }
}

async function cancelTask(task, button) {
  const key = `${task.mode}:${task.id}`;
  if (taskCancellations.has(key)) return;
  taskCancellations.add(key);
  button.disabled = true;
  try {
    const updated = await api(`/api/jobs/${encodeURIComponent(task.id)}/cancel`, { method: 'POST' });
    applyJobUpdates([updated]);
  } catch (error) { showToast(error.message); }
  finally {
    taskCancellations.delete(key);
    button.disabled = false;
    loadJobs();
  }
}

function renderTaskCard(task) {
  const card = el('article', '', 'job-card');
  card.dataset.taskId = task.id;
  card.dataset.taskMode = task.mode;
  const top = el('div', '', 'job-top');
  const heading = el('div', '', 'job-heading');
  let type = jobModeLabels[task.mode];
  if (task.params?.recipe === 'upscale') type = task.params.upscaleFinish ? 'AI 超分' : '提高分辨率';
  if (jobIsRecreate(task)) type = '文生图 · 重画';
  if (task.params?.promptAction === 'polish') type = 'AI 润色';
  if (outfitLabels[task.params?.outfitAction]) type = outfitLabels[task.params.outfitAction];
  heading.append(el('span', type, 'job-type'), el('strong', task.title || '未命名任务'));
  top.append(heading, el('span', jobStatusLabels[task.status] || task.status, `job-status ${task.status}`));
  card.append(top);

  const facts = el('div', '', 'job-facts muted small-note');
  if (task.params?.targetOutputSize) {
    const size = (task.params.outputSize || task.params.targetOutputSize).replace('x', ' × ');
    facts.append(el('span', (task.params.outputSize ? '已核对 ' : '目标 ') + size + ' px'));
  } else if (task.params?.outputResolution) {
    const dimensions = task.params.outputSize?.replace('x', ' × ');
    facts.append(el('span', dimensions ? task.params.outputResolution + ' · ' + dimensions + ' px' : task.params.outputResolution));
  }
  if (task.mode === 'prompt_drafts') {
    const count = task.params.count;
    facts.append(el('span', ['completed', 'partial'].includes(task.status)
      ? `草稿 ${task.params.completedCount ?? count} / ${count} 条 · 已入库 ${task.params.savedIndexes?.length || 0} 条`
      : `申请生成 ${count} 条`));
  }
  if (task.mode === 'mix_refine' && task.status === 'completed') facts.append(el('span', '已收录到待拍'));
  if (task.mode === 'portrait_create' && task.status === 'completed') {
    facts.append(el('span', '已收录到待拍 ' + task.params.savedPromptIds.length + ' / ' + task.params.count + ' 条'));
  }
  const source = task.sourceAsset;
  if (source?.id) {
    facts.append(taskAction(`来源 · ${source.title}`, 'source', () => locateTaskAsset(source.id)));
  } else if (task.sourceAssetTitle) facts.append(el('span', `来源 · ${task.sourceAssetTitle}`));
  const preset = task.params?.stylePreset;
  if (preset) {
    const catalogLabel = state.stylePresets.find(item => item.id === preset)?.label;
    // Conversion titles preserve the label used when the request was submitted.
    const title = task.title || '';
    const separator = ' · ';
    const split = title.lastIndexOf(separator);
    const savedStyleLabel = task.params.presetKind === 'style' && split >= 0
      ? (catalogLabel && title.endsWith(separator + catalogLabel) ? catalogLabel : title.slice(split + separator.length))
      : '';
    const label = task.params.recreateLabel || task.params.stylePresetLabel || savedStyleLabel || catalogLabel || preset;
    facts.append(el('span', `预设 · ${label}`));
  } else if (task.params?.studioStyleLabel) facts.append(el('span', `画风 · ${task.params.studioStyleLabel}`));
  if (task.params?.outfitAction === 'try-on' && task.params.modelPromptSource) {
    facts.append(el('span', `人物参考 · ${task.params.modelPromptSource}`));
  }
  const actual = task.params?.model || task.params?.textModel || task.textModel;
  const requested = task.params?.requestedModel;
  if (jobIsImage(task)) {
    const label = imageModelLabel(task.params);
    if (label) facts.append(label);
  } else if (actual || requested) facts.append(el('span', `${actual ? '模型' : '请求模型'} · ${actual || requested}`));
  if (task.createdAt && Number.isFinite(Date.parse(task.createdAt))) {
    const time = el('time', taskTime.format(new Date(task.createdAt)));
    time.dateTime = task.createdAt;
    facts.append(time);
  }
  if (facts.childElementCount) card.append(facts);
  if (task.error) card.append(el('div', task.error, 'job-error'));

  const actions = el('div', '', 'job-actions');
  if (task.mode === 'portrait_create') {
    const creation = el('a', jobIsActive(task) ? '查看进度' : '查看记录', 'link-btn small');
    creation.href = '/create?id=' + encodeURIComponent(task.id);
    actions.append(creation);
  }
  if (task.mode === 'prompt_drafts') {
    if (['completed', 'partial'].includes(task.status)) {
      actions.append(taskAction('查看草稿', 'drafts', () => openTaskDrafts(task)));
    }
  }
  if (task.assetId && (task.status === 'completed' || task.status === 'partial')) {
    if (jobIsImage(task)) actions.append(taskAction('查看成片', 'preview', () => {
      openAssetLightbox(`/api/assets/${encodeURIComponent(task.assetId)}/image`, task.title);
    }));
    actions.append(taskAction('定位资产', 'locate', () => locateTaskAsset(task.assetId)));
  }
  if (jobIsImage(task) && task.rerunnable) {
    const rerun = taskAction('重跑', 'rerun', event => rerunTask(task, event.currentTarget));
    rerun.disabled = taskReruns.has(task.id);
    actions.append(rerun);
  } else if (jobIsImage(task) && task.rerunUnavailableReason && !jobIsActive(task)) {
    card.append(el('div', task.rerunUnavailableReason, 'muted small-note'));
  }
  if (task.status === 'queued' && !['mix_refine', 'portrait_create'].includes(task.mode)) {
    const cancel = taskAction('取消', 'cancel', event => cancelTask(task, event.currentTarget));
    cancel.disabled = taskCancellations.has(`${task.mode}:${task.id}`);
    actions.append(cancel);
  }
  if (actions.childElementCount) card.append(actions);
  return card;
}

function renderJobs(items) {
  const jobs = items.filter(job => jobModeLabels[job.mode]);
  const signature = JSON.stringify([jobs, taskView.total, taskView.offset, taskView.status, taskView.kind, taskView.query, state.stylePresets.map(({ id, label }) => [id, label])]);
  if (signature === taskListSignature) return;
  taskListSignature = signature;
  const active = document.activeElement?.closest('[data-task-action]');
  const activeTask = active?.closest('[data-task-id]');
  const list = byId('tasks-list');
  const empty = taskView.query ? '没有找到匹配的任务，试试其他关键词。' : taskView.status === 'active' ? '现在没有进行中或排队的任务。' : '这里暂时没有任务。';
  list.replaceChildren(...(jobs.length ? jobs.map(renderTaskCard) : [el('p', empty, 'task-empty')]));
  const first = taskView.total ? taskView.offset + 1 : 0;
  const last = Math.min(taskView.offset + jobs.length, taskView.total);
  byId('tasks-range').textContent = `显示 ${first}–${last} / ${taskView.total} 条`;
  byId('tasks-page').textContent = `第 ${Math.floor(taskView.offset / taskView.limit) + 1} / ${Math.max(1, Math.ceil(taskView.total / taskView.limit))} 页`;
  byId('tasks-prev').disabled = taskView.offset === 0;
  byId('tasks-next').disabled = taskView.offset + taskView.limit >= taskView.total;
  if (activeTask) {
    const sameTask = all('[data-task-id]').find(card => card.dataset.taskId === activeTask.dataset.taskId);
    const sameAction = sameTask?.querySelector(`[data-task-action="${active.dataset.taskAction}"]`);
    (sameAction || byId('tasks-close')).focus({ preventScroll: true });
  }
}

function imageModelLabel(params = {}) {
  const selected = params.acceptedModel || params.requestedModel;
  const model = selected || params.model;
  if (!model) return null;
  const label = params.acceptedModel ? '生图模型' : params.requestedModel ? '请求模型' : '记录模型';
  const fallback = params.modelFallbacks?.length ? ' · 已从 ' + params.requestedModel + ' 回退' : '';
  const line = el('span', label + ' · ' + model + fallback, 'muted small-note');
  if (params.modelSource === 'provider' && params.model !== model) line.title = '接口回报名称 · ' + params.model;
  return line;
}

// ---------------- Picker Modal (Assets) ----------------
function setTryOnReference(reference) {
  state.tryOnReference = reference;
  if (state.selectedAsset?.outfitAction === 'try-on') renderAssetDetail();
  renderStudioControls();
}

function tryOnReferenceControls() {
  const wrap = el('div', '', 'detail-actions try-on-reference');
  const reference = state.tryOnReference;
  if (reference?.previewUrl) {
    const img = el('img');
    img.src = reference.previewUrl;
    img.alt = '';
    wrap.append(img);
  }
  const referenceType = reference?.kind === 'text' ? '文字模特' : THREE_VIEW_TAG;
  wrap.append(el('span', reference ? referenceType + ' · ' + reference.label : '默认人物', 'small-note'));
  const choose = el('button', reference?.kind === 'asset' ? '更换三视图' : '选择三视图', 'ghost-btn small');
  choose.type = 'button';
  choose.addEventListener('click', () => openAssetPicker(setTryOnReference, THREE_VIEW_TAG));
  wrap.append(choose, TextModels.button('选择文字模特', () => TextModels.open({kind:'model', choose:item =>
    setTryOnReference({assetId:item.id,label:item.title,kind:'text'})
  })));
  if (reference) {
    const reset = el('button', '用默认人物', 'link-btn small');
    reset.type = 'button';
    reset.addEventListener('click', () => setTryOnReference(null));
    wrap.append(reset);
  }
  return wrap;
}

let pickerStarOnly = false;
let pickerCallback = null;
let pickerCategory = '';
let pickerVersion = 0;
let pickerOffset = 0;

function openAssetPicker(onSelect, category = '') {
  pickerCategory = category;
  byId('picker-title').textContent = category === THREE_VIEW_TAG ? '选择三视图' : '从资产库选择参考图';
  pickerCallback = onSelect;
  pickerStarOnly = false;
  byId('picker-search').value = '';
  byId('picker-star-only').setAttribute('aria-pressed', 'false');
  byId('modal-picker').showModal();
  refreshPickerGrid();
}

async function refreshPickerGrid(append = false) {
  const version = ++pickerVersion;
  const more = byId('picker-more');
  more.hidden = true;
  const grid = byId('picker-grid');
  if (!append) grid.replaceChildren(el('div', '加载中...', 'muted'));
  const q = byId('picker-search').value.trim();

  try {
    const offset = append ? pickerOffset : 0;
    const params = new URLSearchParams({limit:'80', offset:String(offset)});
    if (pickerCategory) params.set('category', pickerCategory);
    if (q) params.set('q', q);
    if (pickerStarOnly) params.set('starred', '1');
    const data = await api(`/api/assets?${params.toString()}`);
    if (version !== pickerVersion) return;
    if (!append) grid.replaceChildren();
    pickerOffset = offset + data.items.length;
    more.hidden = pickerOffset >= data.total;
    if (!pickerOffset) {
      grid.append(el('div', pickerCategory === THREE_VIEW_TAG ? '没有匹配的三视图。' : '没有匹配资产', 'muted'));
      return;
    }
    for (const item of data.items) {
      const card = el('button', '', 'picker-card');
      card.type = 'button';
      const img = document.createElement('img');
      img.src = assetDisplayUrl(item);
      img.loading = 'lazy';
      card.append(img, el('span', (item.starred ? '★ ' : '') + item.title));
      card.addEventListener('click', () => {
        byId('modal-picker').close();
        pickerCallback({ kind: 'asset', assetId: item.id, label: item.title, previewUrl: assetDisplayUrl(item) });
      });
      grid.append(card);
    }
  } catch (err) {
    if (version === pickerVersion) grid.replaceChildren(el('div', err.message, 'job-error'));
  }
}

// ---------------- Prompt 管理 ----------------
function selectBatchItem(item, selected) {
  if (!selected) librarySelection.delete(item.id);
  else if (!librarySelection.has(item.id)) {
    librarySelection.set(item.id, {id: item.id, title: item.title, updatedAt: item.updatedAt});
  }
}

function renderLibrarySelection() {
  const count = librarySelection.size;
  const onPage = libraryPageItems.filter(item => librarySelection.has(item.id)).length;
  const busy = Boolean(libraryBatchAction);
  const selectPage = byId('library-select-page');
  selectPage.checked = libraryPageItems.length > 0 && onPage === libraryPageItems.length;
  selectPage.indeterminate = onPage > 0 && onPage < libraryPageItems.length;
  selectPage.disabled = busy || !libraryPageItems.length;
  for (const box of byId('prompt-list').querySelectorAll('[data-library-select-id]')) {
    box.checked = librarySelection.has(box.dataset.librarySelectId);
    box.disabled = busy || !libraryPageItems.length;
  }
  byId('library-selection-count').textContent = '已选 ' + count + ' 条';
  byId('library-selected-info').hidden = !count;
  byId('library-selection-clear').disabled = busy;
  byId('library-batch-generate').disabled = byId('library-batch-delete').disabled = !count || busy;
}

function libraryBatchFeedback(message, issues = []) {
  byId('library-batch-feedback').hidden = !message;
  byId('library-batch-status').textContent = message;
  const details = byId('library-batch-issues');
  details.hidden = !issues.length;
  if (!issues.length) details.open = false;
  details.querySelector('ul').replaceChildren(...issues.map(issue => el('li', issue)));
}

function setLibrarySelectionGroup(groupId) {
  if (groupId === librarySelectionGroup) return;
  librarySelectionGroup = groupId;
  librarySelection.clear();
  libraryBatchFeedback('');
  renderLibrarySelection();
}

const mixFilterStorage = 'image-studio.portrait-mix.v1.prompt-filter';
const savedMixFilter = readSession(mixFilterStorage);
let mixPromptGroupFilter = typeof savedMixFilter === 'string' ? savedMixFilter : '';
function setMixPromptFilter(groupId) {
  mixPromptGroupFilter = groupId;
  writeSession(mixFilterStorage, groupId);
}

const libraryBatchKeys = 'image-studio.library-batch-requests';
async function runLibraryBatch(action) {
  if (libraryBatchAction || !librarySelection.size) return;
  const records = Array.from(librarySelection.values());
  const count = records.length;
  const group = mixPromptGroupFilter;
  const generating = action === 'generate';
  if (!generating) {
    const visible = new Set(libraryPageItems.map(item => item.id));
    const outside = records.filter(item => !visible.has(item.id)).length;
    const note = outside ? '其中 ' + outside + ' 条不在当前页。' : '';
    if (!window.confirm('确认删除选中的 ' + count + ' 条待拍 Prompt？' + note)) return;
  }
  libraryBatchAction = action;
  renderLibrarySelection();
  libraryBatchFeedback(generating ? '正在提交 ' + count + ' 条生图任务…' : '正在删除 ' + count + ' 条 Prompt…');
  const keys = readSession(libraryBatchKeys) || {};
  const completed = {submitted: 0, existing: 0, deleted: 0, missing: 0};
  const issues = [];
  let processed = 0;
  try {
    for (let offset = 0; offset < count; offset += 100) {
      const chunk = records.slice(offset, offset + 100);
      const items = chunk.map(({id, updatedAt}) => {
        if (!generating) return {id, updatedAt};
        if (!keys[id] || keys[id].updatedAt !== updatedAt || keys[id].group !== group) {
          keys[id] = {updatedAt, group, requestId: crypto.randomUUID()};
        }
        return {id, updatedAt, requestId: keys[id].requestId};
      });
      if (generating) writeSession(libraryBatchKeys, keys);
      const body = generating ? {action, items, outputCount: count} : {action, items};
      if (generating && group) body.mixGroup = group;
      let response;
      try {
        response = await api('/api/prompts/selection', {method: 'POST', body});
        if (!Array.isArray(response.items)) throw new Error('未收到逐条回执');
      } catch (error) {
        issues.push('第 ' + (offset + 1) + ' 至 ' + (offset + chunk.length) + ' 条未确认，可重新提交。' + error.message);
        continue;
      }
      const byPrompt = new Map(response.items.map(result => [result.id, result]));
      const jobs = [];
      for (const record of chunk) {
        const result = byPrompt.get(record.id);
        if (!result) {
          issues.push(record.title + ' · 未收到回执，可重新提交。');
          continue;
        }
        processed++;
        if (Object.hasOwn(completed, result.status)) completed[result.status]++;
        else {
          issues.push(record.title + ' · ' + (result.error || '暂时无法处理'));
        }
        if (result.job) jobs.push(result.job);
        if (Object.hasOwn(completed, result.status) || result.status === 'changed') {
          if (librarySelection.get(record.id) === record) librarySelection.delete(record.id);
          delete keys[record.id];
        }
      }
      if (generating) {
        writeSession(libraryBatchKeys, keys);
        if (jobs.length) applyJobUpdates(jobs);
      }
      if (group === mixPromptGroupFilter) {
        renderLibrarySelection();
        libraryBatchFeedback('已处理 ' + processed + ' / ' + count + ' 条…', issues);
      }
    }
  } catch (error) {
    issues.push('尚有 ' + (count - processed) + ' 条未确认，可重新提交。' + error.message);
  } finally {
    libraryBatchAction = '';
    renderLibrarySelection();
    const parts = generating ? ['已提交 ' + completed.submitted + ' 条生图任务'] : ['已删除 ' + completed.deleted + ' 条'];
    if (completed.existing) parts.push('已有任务 ' + completed.existing + ' 条');
    if (completed.missing) parts.push('已移出 ' + completed.missing + ' 条');
    if (issues.length) parts.push('有未处理项');
    if (group === mixPromptGroupFilter) libraryBatchFeedback(parts.join('，') + '。', issues);
    if (generating && (completed.submitted || completed.existing)) loadJobs();
    if (state.view === 'prompts') loadPromptPage(promptOffset);
  }
}

function renderLibraryGenerateButton(button, item) {
  const submitting = libraryGenerateRequests.get(item.id)?.submitting;
  button.dataset.generatePrompt = item.id;
  button.textContent = submitting ? '提交中…' : item.activeJobId ? '生成中…' : '立即生图';
  button.disabled = Boolean(submitting || item.activeJobId);
  button.setAttribute('aria-label', button.textContent + ' · ' + item.title);
}

function promptCategoryLabel(item) {
  return (item.categories || []).join('、');
}

async function generateLibraryPrompt(item) {
  if (!item || item.activeJobId) return;
  let request = libraryGenerateRequests.get(item.id);
  if (request?.submitting) return;
  if (!request || request.updatedAt !== item.updatedAt) {
    request = { requestId: crypto.randomUUID(), updatedAt: item.updatedAt };
    libraryGenerateRequests.set(item.id, request);
  }
  const updateButtons = () => {
    for (const button of all('[data-generate-prompt]')) {
      if (button.dataset.generatePrompt === item.id) renderLibraryGenerateButton(button, item);
    }
  };
  request.submitting = true;
  updateButtons();
  try {
    const job = await api(`/api/prompts/${encodeURIComponent(item.id)}/generate`, {
      method: 'POST', body: { requestId: request.requestId, updatedAt: request.updatedAt, ...(mixPromptGroupFilter && {mixGroup: mixPromptGroupFilter}) },
    });
    if (jobIsActive(job)) item.activeJobId = job.id;
    libraryGenerateRequests.delete(item.id);
    applyJobUpdates([job]);
    showToast('已提交生图，可在任务中心查看');
    loadJobs();
  } catch (error) {
    if (error.status >= 400 && error.status < 500) libraryGenerateRequests.delete(item.id);
    showToast(error.message);
  } finally {
    request.submitting = false;
    updateButtons();
    if (state.view === 'prompts') loadPromptPage(promptOffset, selectedPrompt?.id, true);
  }
}

function selectLibraryPrompt(item) {
  if (selectedPrompt?.id !== item?.id) byId('prompt-detail-scroll').scrollTop = 0;
  selectedPrompt = item;
  byId('prompt-empty').hidden = Boolean(item);
  byId('prompt-detail').hidden = !item;
  byId('prompt-detail-actions').hidden = !item;
  byId('prompt-spell-board').hidden = !item || !SpellBoard.supports(item);
  for (const button of byId('prompt-list').querySelectorAll('[data-prompt-id]')) {
    button.setAttribute('aria-pressed', String(button.dataset.promptId === item?.id));
  }
  if (!item) return;
  renderLibraryGenerateButton(byId('prompt-generate'), item);
  byId('prompt-delete').disabled = Boolean(item.activeJobId);
  byId('prompt-detail-title').textContent = item.title;
  const category = promptCategoryLabel(item);
  byId('prompt-detail-categories').textContent = category ? '成片分类 · ' + category : '';
  byId('prompt-detail-source').textContent = item.source ? `来源 · ${item.source}` : '';
  byId('prompt-detail-text').textContent = item.prompt;
}

async function findPromptPage(params, id, signal) {
  const scopes = [new URLSearchParams(params)];
  // Editing the wording can change the predicted category or remove a search match.
  if (params.has('category')) {
    const allCategories = new URLSearchParams(params);
    allCategories.delete('category');
    scopes.push(allCategories);
  }
  if (params.get('q') || params.has('mixGroup')) scopes.push(new URLSearchParams({q: '', limit: PROMPT_PAGE_SIZE}));
  let firstPage;
  for (const scope of scopes) {
    for (let offset = 0; ; offset += PROMPT_PAGE_SIZE) {
      scope.set('offset', offset);
      const page = await api('/api/prompts?' + scope, { signal });
      if (!firstPage) firstPage = { page, params: new URLSearchParams(scope) };
      if (page.items.some(item => item.id === id)) return { page, params: scope };
      if (offset + page.items.length >= page.total || !page.items.length) break;
    }
  }
  return firstPage;
}

async function loadPromptPage(offset = 0, preferredId = selectedPrompt?.id, background = false, locate = false) {
  if (background && promptListRequest) return;
  promptListRequest?.abort();
  const controller = new AbortController();
  promptListRequest = controller;
  promptOffset = offset;
  setLibrarySelectionGroup(mixPromptGroupFilter);
  let query = byId('prompt-search').value.trim();
  let params = new URLSearchParams({ q: query, limit: PROMPT_PAGE_SIZE, offset });
  if (byId('prompt-category').value) params.set('category', byId('prompt-category').value);
  byId('prompt-mix-filter').hidden = !mixPromptGroupFilter;
  if (mixPromptGroupFilter) params.set('mixGroup', mixPromptGroupFilter);
  const list = byId('prompt-list');
  const status = byId('prompt-page-status');
  const previous = byId('prompt-prev');
  const next = byId('prompt-next');
  const retry = byId('prompt-retry');
  if (!background) {
    libraryPageItems = [];
    renderLibrarySelection();
    previous.disabled = next.disabled = true;
    status.textContent = '加载中…';
  }
  retry.hidden = true;
  try {
    let page;
    if (locate) {
      list.replaceChildren();
      selectLibraryPrompt(null);
      byId('prompt-empty').textContent = '正在定位 Prompt…';
      ({ page, params } = await findPromptPage(params, preferredId, controller.signal));
    } else {
      page = await api('/api/prompts?' + params, { signal: controller.signal });
    }
    if (controller.signal.aborted || promptListRequest !== controller) return;
    if (locate) {
      offset = promptOffset = Number(params.get('offset'));
      query = byId('prompt-search').value = params.get('q') || '';
      byId('prompt-category').value = params.get('category') || '';
      setMixPromptFilter(params.get('mixGroup') || '');
      setLibrarySelectionGroup(mixPromptGroupFilter);
      byId('prompt-mix-filter').hidden = !mixPromptGroupFilter;
    }
    const { items, total } = page;
    const pageKey = params.toString();
    if (offset && offset >= total) {
      return loadPromptPage(Math.max(0, Math.floor((total - 1) / PROMPT_PAGE_SIZE) * PROMPT_PAGE_SIZE), preferredId, background);
    }
    libraryPageItems = items;
    const scrollTop = loadedPromptPage === pageKey ? list.scrollTop : 0;
    const focused = list.contains(document.activeElement) ? document.activeElement : null;
    if (background) preferredId = selectedPrompt?.id;
    list.replaceChildren(...items.map(item => {
      const button = el('button', '', 'prompt-library-row');
      button.type = 'button';
      button.dataset.promptId = item.id;
      const preview = item.prompt.slice(0, 140);
      button.append(el('strong', item.title));
      const summary = el('span', '', 'prompt-row-summary');
      const category = promptCategoryLabel(item);
      if (category) {
        const label = el('span', category, 'prompt-row-category');
        label.title = '成片分类 · ' + category;
        summary.append(label);
      }
      summary.append(el('span', preview, 'muted'));
      button.append(summary);
      button.addEventListener('click', () => selectLibraryPrompt(item));
      const box = el('input');
      box.type = 'checkbox';
      box.dataset.librarySelectId = item.id;
      box.setAttribute('aria-label', '选择待拍 · ' + item.title);
      box.addEventListener('change', () => {
        selectBatchItem(item, box.checked);
        renderLibrarySelection();
      });
      const generate = el('button', '', 'ghost-btn small');
      generate.type = 'button';
      renderLibraryGenerateButton(generate, item);
      generate.addEventListener('click', () => generateLibraryPrompt(item));
      const row = el('div', '', 'prompt-library-item');
      row.append(box, button, generate);
      return row;
    }));
    const match = items.find(item => item.id === preferredId);
    const missing = locate && !match;
    const empty = byId('prompt-empty');
    const keepEmpty = background && empty.dataset.missingId && !selectedPrompt && loadedPromptPage === pageKey;
    selectLibraryPrompt(match || (missing || keepEmpty ? null : items[0]) || null);
    if (missing) {
      empty.dataset.missingId = preferredId;
      empty.textContent = '这条 Prompt 已移出管理。';
    } else if (!keepEmpty) {
      delete empty.dataset.missingId;
      empty.textContent = query || params.has('category') ? '没有匹配的 Prompt。' : mixPromptGroupFilter ? '本组暂无待生成的 Prompt。' : '还没有 Prompt。';
    }
    renderLibrarySelection();
    status.textContent = total ? `${offset + 1}–${offset + items.length} / ${total} 条` : '共 0 条';
    if (focused) {
      const key = Object.keys(focused.dataset).find(name => ['librarySelectId','generatePrompt','promptId'].includes(name));
      const replacement = key && [...list.querySelectorAll('button,input')].find(b => b.dataset[key] === focused.dataset[key] && !b.disabled);
      (replacement || list.querySelector('[aria-pressed="true"]'))?.focus({ preventScroll: true });
    }
    list.scrollTop = scrollTop;
    if (locate && match) {
      const row = list.querySelector('[aria-pressed="true"]');
      row.focus({preventScroll: true});
      row.scrollIntoView({block: 'nearest'});
    }
    loadedPromptPage = pageKey;
    previous.disabled = offset === 0;
    next.disabled = offset + items.length >= total;
    return { items, total };
  } catch (error) {
    if (controller.signal.aborted) return;
    retry.dataset.focusId = locate ? preferredId : '';
    if (background) {
      promptTaskCounts = '';
      retry.hidden = false;
      status.textContent = '暂时无法刷新，正在重试…';
      return;
    }
    list.replaceChildren();
    selectLibraryPrompt(null);
    byId('prompt-empty').textContent = '暂时无法加载 Prompt。';
    status.textContent = error.message;
    retry.hidden = false;
  } finally {
    if (promptListRequest === controller) promptListRequest = null;
  }
}

function openLibraryEditor(item) {
  editingPrompt = item;
  byId('prompt-editor-heading').textContent = item ? '编辑 Prompt' : '添加 Prompt';
  byId('prompt-editor-title').value = item?.title || '';
  byId('prompt-editor-text').value = item?.prompt || '';
  byId('prompt-editor-error').hidden = true;
  byId('prompt-editor').showModal();
  byId('prompt-editor-title').focus();
}

function closeLibraryEditor() {
  if (byId('prompt-save').disabled) return;
  const changed = byId('prompt-editor-title').value !== (editingPrompt?.title || '')
    || byId('prompt-editor-text').value !== (editingPrompt?.prompt || '');
  if (!changed || window.confirm('放弃未保存的修改？')) byId('prompt-editor').close();
}

function batchError(message = '') {
  const error = byId('prompt-batch-error');
  error.textContent = message;
  error.hidden = !message;
}

function setBatchStep(review) {
  byId('prompt-batch-manual').hidden = review || Boolean(draftReview);
  byId('prompt-batch-review').hidden = !review;
  byId('prompt-batch-save').hidden = !review;
  byId('prompt-batch-status').textContent = '';
  batchError();
}

function openBatchEditor(task = null) {
  draftReview = task ? {id: task.id} : null;
  byId('prompt-batch-heading').textContent = task ? task.title || '提示词草稿' : '批量新增提示词';
  byId('prompt-batch-input').value = '';
  byId('prompt-batch-rows').replaceChildren();
  byId('prompt-batch-back').hidden = Boolean(draftReview);
  setBatchStep(false);
  byId('prompt-batch-editor').showModal();
  byId(task ? 'prompt-batch-close' : 'prompt-batch-input').focus();
}

async function openTaskDrafts(task) {
  openBatchEditor(task);
  const review = draftReview;
  byId('prompt-batch-status').textContent = '正在读取草稿…';
  try {
    const job = await api(`/api/jobs/${encodeURIComponent(task.id)}`);
    if (draftReview !== review) return;
    reviewDrafts(job.params.drafts, job.params.savedIndexes || []);
  } catch (error) {
    if (draftReview !== review) return;
    byId('prompt-batch-status').textContent = '';
    batchError(error.message);
  }
}

function draftRowsEdited() {
  return [...byId('prompt-batch-rows').querySelectorAll('input, textarea')].some(field =>
    field.type === 'checkbox' ? field.checked !== field.defaultChecked : field.value !== field.defaultValue);
}

function closeBatchEditor() {
  if (savingDrafts) return;
  const dirty = draftReview ? draftRowsEdited() : byId('prompt-batch-input').value.trim() || byId('prompt-batch-rows').childElementCount;
  if (dirty && !window.confirm(draftReview ? '放弃本次修改，返回任务中心？' : '退出并放弃本次未保存的提示词？')) return;
  draftReview = null;
  byId('prompt-batch-editor').close();
}

function updateDraftSelection() {
  const rows = byId('prompt-batch-rows');
  const count = rows.querySelectorAll('input[type="checkbox"]:checked').length;
  byId('prompt-batch-status').textContent = `已选 ${count} / ${rows.childElementCount} 条`;
  byId('prompt-batch-save').textContent = `保存 ${count} 条`;
  byId('prompt-batch-save').disabled = !count || savingDrafts;
}

function reviewDrafts(items, savedIndexes = []) {
  const saved = new Set(savedIndexes);
  const rows = items.map(({ title, prompt }, index) => {
    const row = el('div', '', 'prompt-draft-row');
    row.dataset.draftIndex = index;
    const choice = el('label', '', 'prompt-draft-choice');
    const checkbox = el('input');
    checkbox.type = 'checkbox';
    checkbox.disabled = saved.has(index);
    checkbox.checked = checkbox.defaultChecked = !checkbox.disabled;
    choice.append(checkbox, `第 ${index + 1} 条${checkbox.disabled ? ' · 已入库 · 原始草稿' : ''}`);
    const titleLabel = el('label', '标题', 'field');
    const titleInput = el('input');
    titleInput.type = 'text';
    titleInput.defaultValue = title;
    titleLabel.append(titleInput);
    const bodyLabel = el('label', '正文', 'field');
    const bodyInput = el('textarea');
    bodyInput.defaultValue = prompt;
    bodyInput.rows = 3;
    titleInput.disabled = bodyInput.disabled = checkbox.disabled;
    bodyLabel.append(bodyInput);
    checkbox.addEventListener('change', () => {
      titleInput.disabled = bodyInput.disabled = !checkbox.checked;
      updateDraftSelection();
    });
    row.append(choice, titleLabel, bodyLabel);
    return row;
  });
  byId('prompt-batch-rows').replaceChildren(...rows);
  setBatchStep(true);
  updateDraftSelection();
  (draftReview ? byId('prompt-batch-close') : byId('prompt-batch-back')).focus();
}

function parsePromptBatch() {
  const input = byId('prompt-batch-input').value;
  const lines = input.split('\n');
  // A separator on its own line keeps paragraph breaks inside each prompt.
  let parts = lines;
  if (lines.some(line => line.trim() === '---')) {
    const groups = [[]];
    for (const line of lines) {
      if (line.trim() === '---') groups.push([]);
      else groups[groups.length - 1].push(line);
    }
    parts = groups.map(group => group.join('\n'));
  }
  const prompts = parts.filter(part => part.trim());
  if (!prompts.length || prompts.length > 100) {
    batchError('每批可预览 1 至 100 条提示词。');
    byId('prompt-batch-input').focus();
    return;
  }
  reviewDrafts(prompts.map(prompt => ({
    title: Array.from(prompt.trim().split('\n')[0]).slice(0, 32).join(''),
    prompt,
  })));
}

function backToBatchInput() {
  if (draftRowsEdited() && !window.confirm('返回输入后将丢弃预览中的修改，继续？')) return;
  byId('prompt-batch-rows').replaceChildren();
  setBatchStep(false);
  byId('prompt-batch-input').focus();
}

async function savePromptBatch() {
  if (savingDrafts) return;
  const rows = byId('prompt-batch-rows');
  const items = [];
  for (const row of rows.children) {
    if (!row.querySelector('[type=checkbox]').checked) continue;
    const title = row.querySelector('[type=text]');
    const prompt = row.querySelector('textarea');
    if (!title.value.trim() || !prompt.value.trim()) {
      batchError('请补全所选提示词的标题和正文。');
      (title.value.trim() ? prompt : title).focus();
      return;
    }
    const item = { title: title.value, prompt: prompt.value };
    if (draftReview) item.index = Number(row.dataset.draftIndex);
    items.push(item);
  }
  if (!items.length) return;
  savingDrafts = true;
  rows.inert = true;
  byId('prompt-batch-back').disabled = byId('prompt-batch-close').disabled = true;
  byId('prompt-batch-save').disabled = true;
  byId('prompt-batch-status').textContent = '正在保存…';
  batchError();
  try {
    const result = draftReview
      ? await api(`/api/jobs/${encodeURIComponent(draftReview.id)}/save-drafts`, { method: 'POST', body: { items } })
      : await api('/api/prompts/batch', { method: 'POST', body: { items, mode: 'manual' } });
    const savedFromTask = Boolean(draftReview);
    draftReview = null;
    byId('prompt-batch-editor').close();
    if (savedFromTask) loadJobs();
    await loadPromptPage(promptOffset, selectedPrompt?.id || result.items[0]?.id);
    showToast(`已新增 ${result.items.length} 条${result.skipped ? `，跳过重复 ${result.skipped} 条` : ''}`);
  } catch (error) {
    batchError(error.message);
  } finally {
    savingDrafts = false;
    rows.inert = false;
    byId('prompt-batch-back').disabled = byId('prompt-batch-close').disabled = false;
    if (byId('prompt-batch-editor').open) updateDraftSelection();
  }
}

async function saveLibraryPrompt(event) {
  event.preventDefault();
  const save = byId('prompt-save');
  if (save.disabled) return;
  const titleField = byId('prompt-editor-title');
  const textField = byId('prompt-editor-text');
  const errorText = byId('prompt-editor-error');
  const title = titleField.value.trim();
  const prompt = textField.value;
  if (!title || !prompt.trim()) {
    errorText.textContent = '请填写标题和正文。';
    errorText.hidden = false;
    return;
  }
  const editing = editingPrompt;
  save.disabled = titleField.disabled = textField.disabled = byId('prompt-editor-close').disabled = true;
  errorText.hidden = true;
  try {
    const path = editing ? `/api/prompts/${encodeURIComponent(editing.id)}` : '/api/prompts';
    const saved = await api(path, {
      method: editing ? 'PATCH' : 'POST',
      body: {title, prompt, ...(editing && {updatedAt: editing.updatedAt})},
    });
    byId('prompt-editor').close();
    if (editing) librarySelection.delete(editing.id);
    await loadPromptPage(0, saved.id, false, true);
    showToast(saved.deduplicated ? '正文已存在，已合并为一条 Prompt' : '已保存 Prompt');
  } catch (error) {
    errorText.textContent = error.message;
    errorText.hidden = false;
  } finally {
    save.disabled = titleField.disabled = textField.disabled = byId('prompt-editor-close').disabled = false;
  }
}

async function deleteLibraryPrompt() {
  const item = selectedPrompt;
  if (!item || item.activeJobId || !window.confirm(`确认删除 Prompt「${item.title}」？`)) return;
  const button = byId('prompt-delete');
  button.disabled = true;
  try {
    await api(`/api/prompts/${encodeURIComponent(item.id)}`, {method: 'DELETE', body: {updatedAt: item.updatedAt}});
    librarySelection.delete(item.id);
    await loadPromptPage(promptOffset);
    showToast('已删除 Prompt');
  } catch (error) {
    showToast(error.message);
    if ([404, 409].includes(error.status)) await loadPromptPage(promptOffset, item.id, true);
  } finally {
    button.disabled = Boolean(selectedPrompt?.activeJobId);
  }
}

function useTextInStudio(text, mode = 'text-to-image', cleanInputs = false) {
  if (studioBusy || byId('btn-ai-enhance').disabled || byId('studio-upload-ref').disabled) return showToast('创作台正在处理内容，请稍后再填入。');
  const field = byId('studio-prompt');
  if (field.value.trim() && field.value !== text && !window.confirm('用这段提示词替换创作台当前草稿？')) return;
  if (cleanInputs) {
    state.studioRefs = [];
    studioSelections.set('text-to-image', 'basic-image');
    byId('studio-prompt-module').value = 'general';
  }
  field.value = text;
  state.promptUndoStack = [];
  byId('btn-undo-prompt').hidden = true;
  switchView('studio');
  selectStudioMode(mode, mode === 'text-to-text' ? 'basic-text' : 'basic-image');
  field.focus();
  return true;
}

function openSpellBoard(item, fromAsset) {
  const ref = fromAsset ? {assetId:item.id, label:item.title, previewUrl:assetDisplayUrl(item)} : null;
  SpellBoard.open(item, ref);
}

function fillStudioFromLibrary() {
  if (selectedPrompt) useTextInStudio(selectedPrompt.prompt);
}

// ---------------- Event Bindings ----------------
let socialPublishIds = [];
let manualBusy = false;
let manualPlatform = 'xiaohongshu';

async function prepareManualPublish(ids, platform) {
  const status = byId('manual-prepare-result');
  const retry = byId('manual-retry');
  retry.hidden = true;
  status.textContent = '正在根据标题生成文案并保存图片…';
  try {
    status.textContent = await prepareManualPublishPackage(ids, platform);
  } catch (error) {
    status.textContent = `准备失败：${error.message}`;
    retry.hidden = false;
  }
}

function bindEvents() {
  const viewer = byId('asset-detail');
  const viewButton = byId('asset-detail-view');
  viewButton.addEventListener('click', () => {
    if (byId('asset-zoom-pane').hidden) {
      const asset = state.selectedAsset;
      if (asset) zoomDetailImage(assetDisplayUrl(asset), asset.title);
    } else {
      showAssetDetails();
      viewButton.focus();
    }
  });
  byId('asset-detail-scale').addEventListener('click', event => {
    const native = byId('asset-zoom-pane').classList.toggle('native-size');
    event.currentTarget.setAttribute('aria-pressed', String(native));
    event.currentTarget.textContent = native ? '适应窗口' : '原始尺寸';
  });
  byId('asset-detail-close').addEventListener('click', closeAssetDetail);
  viewer.addEventListener('cancel', event => {
    event.preventDefault();
    if (!byId('asset-zoom-pane').hidden && state.selectedAsset) viewButton.click();
    else closeAssetDetail();
  });
  viewer.addEventListener('click', event => {
    if (event.target === viewer) closeAssetDetail();
  });
  byId('selection-publish').addEventListener('click', async () => {
    const panel = byId('manual-publish-panel');
    panel.hidden = false;
    if (manualBusy) return;
    const ids = [...state.selectedIds];
    if (!ids.length) { panel.hidden = true; return showToast('请先选择图片'); }
    socialPublishIds = ids;
    manualPlatform = byId('manual-publish-platform').value;
    manualBusy = true;
    byId('selection-publish').textContent = '准备中…';
    byId('manual-publish-selection').textContent = `已选 ${ids.length} 张 · ${manualPlatform === 'douyin' ? '抖音' : '小红书'} · 文案依据资产标题`;
    await prepareManualPublish(ids, manualPlatform);
    manualBusy = false;
    byId('selection-publish').textContent = '手动发布';
  });
  byId('manual-close').addEventListener('click', () => { byId('manual-publish-panel').hidden = true; });
  byId('manual-retry').addEventListener('click', async () => {
    if (manualBusy) return;
    manualBusy = true;
    await prepareManualPublish([...socialPublishIds], manualPlatform);
    manualBusy = false;
  });
  for (const btn of all('.nav-btn[data-view]')) {
    btn.addEventListener('click', () => switchView(btn.dataset.view));
  }
  window.addEventListener('hashchange', followViewHash);
  byId('builtin-select').addEventListener('change', event => {
    const item = builtinItems.find(entry => entry.id === event.target.value);
    if (item) selectBuiltinPrompt(item);
  });
  byId('btn-auth').addEventListener('click', () => checkAuth(true));
  byId('btn-rescan').addEventListener('click', rescanWorkspace);

  byId('prompt-mix-filter-clear').addEventListener('click', () => {
    setMixPromptFilter('');
    loadPromptPage(0);
  });
  byId('prompt-search').addEventListener('input', () => loadPromptPage(0));
  const categoryFilter = byId('prompt-category');
  for (const category of ASSET_CATEGORIES)
    categoryFilter.add(new Option(category, category));
  categoryFilter.addEventListener('change', () => {
    byId('prompt-list').replaceChildren();
    selectLibraryPrompt(null);
    byId('prompt-empty').textContent = '加载中…';
    loadPromptPage(0);
  });
  byId('prompt-prev').addEventListener('click', () => loadPromptPage(Math.max(0, promptOffset - PROMPT_PAGE_SIZE)));
  byId('prompt-next').addEventListener('click', () => loadPromptPage(promptOffset + PROMPT_PAGE_SIZE));
  byId('prompt-retry').addEventListener('click', (event) => {
    const id = event.currentTarget.dataset.focusId;
    loadPromptPage(promptOffset, id || selectedPrompt?.id, false, Boolean(id));
  });
  byId('library-select-page').addEventListener('change', event => {
    for (const item of libraryPageItems) selectBatchItem(item, event.target.checked);
    renderLibrarySelection();
  });
  byId('library-selection-clear').addEventListener('click', () => {
    librarySelection.clear();
    renderLibrarySelection();
  });
  byId('library-batch-generate').addEventListener('click', () => runLibraryBatch('generate'));
  byId('library-batch-delete').addEventListener('click', () => runLibraryBatch('delete'));

  byId('prompt-batch-parse').addEventListener('click', parsePromptBatch);
  byId('prompt-batch-save').addEventListener('click', savePromptBatch);
  byId('prompt-batch-back').addEventListener('click', backToBatchInput);
  byId('prompt-batch-close').addEventListener('click', closeBatchEditor);
  byId('prompt-batch-editor').addEventListener('cancel', event => {
    event.preventDefault();
    closeBatchEditor();
  });
  byId('prompt-edit').addEventListener('click', () => openLibraryEditor(selectedPrompt));
  byId('prompt-spell-board').addEventListener('click', () => selectedPrompt && openSpellBoard(selectedPrompt, false));
  byId('prompt-editor-close').addEventListener('click', closeLibraryEditor);
  byId('prompt-editor').addEventListener('cancel', event => {
    event.preventDefault();
    closeLibraryEditor();
  });
  byId('prompt-editor-form').addEventListener('submit', saveLibraryPrompt);
  byId('prompt-delete').addEventListener('click', deleteLibraryPrompt);
  byId('prompt-generate').addEventListener('click', () => generateLibraryPrompt(selectedPrompt));
  byId('prompt-to-studio').addEventListener('click', fillStudioFromLibrary);
  byId('prompt-copy').addEventListener('click', async () => {
    if (!selectedPrompt) return;
    try {
      await navigator.clipboard.writeText(selectedPrompt.prompt);
      showToast('已复制正文');
    } catch { showToast('复制失败，请检查浏览器的剪贴板权限'); }
  });

  // Asset Filters
  const categoryButtons = byId('asset-categories');
  for (const category of ['', ...ASSET_CATEGORIES, UNCATEGORIZED]) {
    const button = el('button', category || '全部分类', 'chip');
    button.type = 'button';
    button.dataset.category = category;
    button.hidden = Boolean(category);
    button.append(el('span', '0'));
    button.setAttribute('aria-pressed', String(category === state.category));
    button.addEventListener('click', () => {
      state.category = state.category === category ? '' : category;
      loadAssets({ reset: true });
    });
    categoryButtons.append(button);
  }
  for (const category of ASSET_CATEGORIES) byId('asset-category-tags').append(new Option(category, category));

  const tagDialog = byId('asset-tag-dialog');
  byId('open-tag-filter').addEventListener('click', () => {
    byId('tag-filter-search').value = '';
    renderTagSearch();
    tagDialog.showModal();
    byId('tag-filter-search').focus();
  });
  byId('tag-filter-close').addEventListener('click', () => tagDialog.close());
  byId('tag-filter-search').addEventListener('input', renderTagSearch);
  for (const id of ['tag-filter-results', 'tag-pills', 'selected-tag-filters']) {
    byId(id).addEventListener('click', event => {
      const button = event.target.closest('[data-filter-tag]');
      if (button) toggleAssetTag(button.dataset.filterTag);
    });
  }
  let searchTimer = null;
  byId('asset-search').addEventListener('input', (e) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.query = e.target.value;
      loadAssets({ reset: true });
    }, 180);
  });
  byId('asset-group').addEventListener('change', (e) => {
    state.sourceGroup = e.target.value;
    loadAssets({ reset: true });
  });
  byId('asset-sort').addEventListener('change', (e) => {
    state.sort = e.target.value;
    loadAssets({ reset: true });
  });
  for (const chip of all('#quick-filters .chip')) {
    chip.addEventListener('click', () => {
      state.filter = chip.dataset.filter;
      loadAssets({ reset: true });
    });
  }
  for (const btn of all('.view-toggle button')) {
    btn.addEventListener('click', () => {
      state.layout = btn.dataset.layout;
      for (const other of all('.view-toggle button')) {
        other.setAttribute('aria-pressed', String(other === btn));
      }
      byId('asset-grid').classList.toggle('list-mode', state.layout === 'list');
    });
  }
  byId('btn-clear-filters').addEventListener('click', () => {
    clearTimeout(searchTimer);
    state.query = '';
    state.filter = 'all';
    state.sourceGroup = '';
    state.category = '';
    state.selectedTags.clear();
    byId('asset-search').value = '';
    loadAssets({ reset: true });
  });
  byId('btn-load-more-assets').addEventListener('click', () => {
    if (retryAssetList) retryAssetList();
    else loadAssets({ more: true });
  });

  // Asset Selection & Actions
  byId('btn-select-all').addEventListener('click', () => {
    if (state.selectedIds.size === state.assets.length && state.assets.length > 0) {
      state.selectedIds.clear();
    } else {
      for (const a of state.assets) state.selectedIds.add(a.id);
    }
    updateAssetSelection();
  });
  byId('selection-clear').addEventListener('click', () => {
    state.selectedIds.clear();
    updateAssetSelection();
  });
  byId('selection-add-garment').addEventListener('click', () => {
    const ids = state.assets.filter(asset => state.selectedIds.has(asset.id) && !asset.tags.includes(GARMENT_TAG)).map(asset => asset.id);
    handleSelectionAction('add_tag', { tag: GARMENT_TAG }, ids);
  });
  byId('selection-star').addEventListener('click', () => handleSelectionAction('star'));
  byId('selection-unstar').addEventListener('click', () => handleSelectionAction('unstar'));
  byId('selection-like').addEventListener('click', () => handleSelectionAction('like'));
  byId('selection-unlike').addEventListener('click', () => handleSelectionAction('unlike'));
  byId('selection-delete').addEventListener('click', () => handleSelectionAction('delete'));
  byId('selection-remove-category').addEventListener('click', (event) => {
    const tag = event.currentTarget.dataset.tag;
    if (!assetListRequest && ASSET_CATEGORIES.includes(tag) && state.category === tag) handleSelectionAction('remove_tag', { tag });
  });
  const submitSelectionTag = async () => {
    const input = byId('selection-tag-input');
    const tag = input.value.trim();
    if (!tag) return showToast('请先输入标签名');
    await handleSelectionAction('add_tag', { tag });
    input.value = '';
  };
  byId('selection-add-tag').addEventListener('click', submitSelectionTag);
  byId('selection-tag-input').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      submitSelectionTag();
    }
  });

  // Studio
  byId('studio-mode').addEventListener('change', () => selectStudioMode(studioMode(), byId('studio-recipe').value));
  byId('studio-recipe').addEventListener('change', () => {
    studioSelections.set(studioMode(), byId('studio-recipe').value);
    byId('ai-clarify-panel').hidden = true;
    renderStudioControls();
  });
  byId('studio-copy-result').addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(byId('studio-result-body').textContent);
      showToast('文字结果已复制');
    } catch { showToast('复制失败，请检查浏览器剪贴板权限'); }
  });
  byId('studio-mix-result').addEventListener('click', () => {
    const result = studioResults.get('image-to-text/describe');
    if (!result?.parts) return;
    const id = 'local:' + crypto.randomUUID();
    try {
      sessionStorage.setItem('image-studio.mix-description', JSON.stringify({
        id, mode: 'text2img', title: result.title, parts: result.parts,
      }));
    } catch {
      return showToast('浏览器无法暂存识图结果，请检查浏览器存储权限。');
    }
    location.assign('/mix?description=' + encodeURIComponent(id));
  });
  byId('btn-ai-enhance').addEventListener('click', runPromptAssist);
  byId('btn-undo-prompt').addEventListener('click', () => {
    const prev = state.promptUndoStack.pop();
    if (prev !== undefined) {
      byId('studio-prompt').value = prev;
      showToast('已恢复上一版草稿');
    }
    byId('btn-undo-prompt').hidden = state.promptUndoStack.length === 0;
  });

  byId('studio-pick-asset').addEventListener('click', () => {
    openAssetPicker(picked => addStudioReferences([picked]));
  });
  byId('studio-upload-ref').addEventListener('change', async (e) => {
    const input = e.target;
    const files = Array.from(input.files);
    if (!files.length) return;
    if (files.length + state.studioRefs.length > 3) {
      input.value = '';
      return showToast('最多使用 3 张参考图，请重新选择。');
    }
    input.disabled = true;
    renderStudioControls();
    try {
      const refs = [];
      for (const file of files) {
        const dataUrl = await readFileAsDataUrl(file);
        refs.push({ kind: 'upload', dataUrl, name: file.name, label: file.name, previewUrl: dataUrl });
      }
      addStudioReferences(refs);
    } catch (error) {
      showToast(error.message);
    } finally {
      input.value = '';
      input.disabled = false;
      renderStudioControls();
    }
  });

  byId('btn-submit-job').addEventListener('click', submitCurrentJob);
  const tasks = byId('modal-tasks');
  byId('btn-tasks').addEventListener('click', () => {
    tasks.showModal();
    loadJobs();
  });
  for (const button of all('[data-task-filter]')) button.addEventListener('click', () => {
    taskView.status = button.dataset.taskFilter;
    taskView.offset = 0;
    for (const item of all('[data-task-filter]')) item.setAttribute('aria-pressed', String(item === button));
    refreshTaskView();
  });
  byId('tasks-kind').addEventListener('change', event => { taskView.kind = event.target.value; taskView.offset = 0; refreshTaskView(); });
  byId('tasks-search').addEventListener('input', event => {
    clearTimeout(taskSearchTimer);
    const query = event.target.value.trim();
    taskSearchTimer = setTimeout(() => { taskView.query = query; taskView.offset = 0; refreshTaskView(); }, 250);
  });
  byId('tasks-prev').addEventListener('click', () => { taskView.offset = Math.max(0, taskView.offset - taskView.limit); refreshTaskView(); });
  byId('tasks-next').addEventListener('click', () => { if (taskView.offset + taskView.limit < taskView.total) { taskView.offset += taskView.limit; refreshTaskView(); } });
  byId('tasks-close').addEventListener('click', () => tasks.close());
  tasks.addEventListener('close', () => loadJobs());

  // Picker modal
  byId('picker-more').addEventListener('click', () => refreshPickerGrid(true));
  byId('picker-close').addEventListener('click', () => byId('modal-picker').close());
  let pickerTimer = null;
  byId('picker-search').addEventListener('input', () => {
    clearTimeout(pickerTimer);
    pickerTimer = setTimeout(refreshPickerGrid, 220);
  });
  byId('picker-star-only').addEventListener('click', () => {
    pickerStarOnly = !pickerStarOnly;
    byId('picker-star-only').setAttribute('aria-pressed', String(pickerStarOnly));
    refreshPickerGrid();
  });

  bindAssetImport();
}

function bindAssetImport() {
  const uploadDialog = byId('modal-upload');
  const importForm = byId('import-form');
  const importFile = byId('import-file');
  const pasteButton = byId('import-paste');
  const preview = byId('import-preview');
  const importSubmit = byId('import-submit');
  const importError = byId('import-error');
  const importCategories = byId('import-categories');
  const importTags = byId('import-tags');
  const draftFields = { title: byId('import-title'), prompt: byId('import-prompt') };
  const editedDraftFields = new Set();
  for (const [key, field] of Object.entries(draftFields)) {
    field.addEventListener('input', () => editedDraftFields.add(key));
  }
  const recognitionAction = byId('import-recognition-action');
  const imageTypes = importFile.accept.split(',');
  let pendingPaste = null;
  let recognition = null;
  let reviewedFile = null;
  const automaticTags = new Set();
  const automaticCategories = new Set();
  let inheritedCategory = '';
  let visualCategoriesEdited = false;
  let tagsEdited = false;
  for (const category of ASSET_CATEGORIES) {
    const label = el('label');
    const checkbox = el('input');
    checkbox.type = 'checkbox';
    checkbox.name = 'category';
    checkbox.value = category;
    if (category === GARMENT_TAG) checkbox.id = 'import-garment';
    label.append(checkbox, category === GARMENT_TAG ? '归入无模特服装' : category);
    importCategories.append(label);
  }
  const categoryInputs = [...importCategories.querySelectorAll('input')];
  const readTags = () => new Set(importTags.value.split(/[,，]/).map(tag => tag.trim()).filter(Boolean));
  function updateSaveAvailability() {
    importSubmit.disabled = Boolean(pendingPaste || recognition || importFile.disabled);
  }
  function recognitionStatus(message = '', action = '') {
    byId('import-recognition-status').textContent = message;
    byId('import-recognition').hidden = !message;
    recognitionAction.textContent = action;
    recognitionAction.hidden = !action;
  }
  function stopRecognition() {
    recognition?.abort();
    recognition = null;
    updateSaveAvailability();
  }
  function clearSuggestions() {
    stopRecognition();
    for (const [key, field] of Object.entries(draftFields)) {
      if (!editedDraftFields.has(key)) field.value = '';
    }
    const keepTagsEmpty = tagsEdited && !importTags.value.trim();
    if (automaticTags.size) importTags.value = [...readTags()].filter(tag => !automaticTags.has(tag)).join('，');
    for (const checkbox of categoryInputs) {
      if (automaticCategories.has(checkbox.value)) checkbox.checked = false;
      if (!visualCategoriesEdited && checkbox.value === inheritedCategory) checkbox.checked = true;
    }
    automaticTags.clear();
    automaticCategories.clear();
    tagsEdited = keepTagsEmpty;
    reviewedFile = null;
    recognitionStatus();
  }
  importTags.addEventListener('input', () => {
    tagsEdited = true;
    const current = readTags();
    for (const tag of automaticTags) if (!current.has(tag)) automaticTags.delete(tag);
  });
  importCategories.addEventListener('change', event => {
    visualCategoriesEdited = true;
    automaticCategories.delete(event.target.value);
  });
  async function suggestImportFields(file) {
    if (!file) return;
    stopRecognition();
    const controller = new AbortController();
    recognition = controller;
    reviewedFile = null;
    updateSaveAvailability();
    recognitionStatus('正在识图，整理标题、分类、标签和 Prompt…', '手动填写');
    try {
      const dataUrl = await readFileAsDataUrl(file);
      if (controller.signal.aborted) return;
      const suggestions = await api('/api/assets/import-suggestions', {
        method: 'POST', body: {dataUrl}, signal: controller.signal,
      });
      if (controller.signal.aborted || !uploadDialog.open || importFile.files[0] !== file) return;
      for (const [key, field] of Object.entries(draftFields)) {
        if (!editedDraftFields.has(key)) {
          field.value = suggestions[key] || '';
        }
      }
      if (!visualCategoriesEdited && suggestions.categories.length) {
        for (const checkbox of categoryInputs) {
          checkbox.checked = suggestions.categories.includes(checkbox.value);
          if (checkbox.checked && checkbox.value !== inheritedCategory) automaticCategories.add(checkbox.value);
        }
      }
      if (!tagsEdited) {
        const current = readTags();
        for (const tag of suggestions.tags) {
          if (!current.has(tag)) automaticTags.add(tag);
        }
        if (automaticTags.size) importTags.value = [...current, ...automaticTags].join('，');
      }
      reviewedFile = file;
      recognitionStatus('请核对标题、分类、标签和 Prompt 后保存。');
    } catch (error) {
      if (!controller.signal.aborted && uploadDialog.open) {
        reviewedFile = file;
        recognitionStatus(`识图失败，可手动填写。${error.message}`, '重新识别');
      }
    } finally {
      if (recognition === controller) {
        recognition = null;
        updateSaveAvailability();
      }
    }
  }
  recognitionAction.addEventListener('click', () => {
    if (recognition) {
      stopRecognition();
      reviewedFile = importFile.files[0];
      recognitionStatus('可手动填写后保存。', '重新识别');
    } else {
      suggestImportFields(importFile.files[0]);
    }
  });
  importForm.addEventListener('reset', () => {
    inheritedCategory = '';
    visualCategoriesEdited = tagsEdited = false;
    editedDraftFields.clear();
    clearSuggestions();
  });
  function showImportError(message) {
    importError.textContent = message;
    importError.hidden = false;
  }
  function updatePreview(file) {
    if (preview.hasAttribute('src')) URL.revokeObjectURL(preview.src);
    preview.removeAttribute('src');
    preview.hidden = !file;
    if (file) preview.src = URL.createObjectURL(file);
  }
  function openImport() {
    const file = importFile.files[0];
    if (!file) {
      inheritedCategory = state.view === 'assets' ? state.category : '';
      visualCategoriesEdited = false;
      for (const checkbox of categoryInputs) checkbox.checked = inheritedCategory === checkbox.value;
    }
    importError.hidden = true;
    uploadDialog.showModal();
    updatePreview(file);
    if (file && file !== reviewedFile) suggestImportFields(file);
  }
  function finishClipboardRead() {
    if (!pendingPaste) return;
    pendingPaste = null;
    pasteButton.disabled = false;
    updateSaveAvailability();
  }
  function selectPastedFile(file) {
    const transfer = new DataTransfer();
    transfer.items.add(file);
    importFile.files = transfer.files;
    importFile.dispatchEvent(new Event('change'));
  }
  byId('btn-upload-asset').addEventListener('click', openImport);
  importFile.addEventListener('change', () => {
    finishClipboardRead();
    importError.hidden = true;
    clearSuggestions();
    updatePreview(importFile.files[0]);
    suggestImportFields(importFile.files[0]);
  });
  document.addEventListener('paste', event => {
    const clipboard = event.clipboardData;
    if (!clipboard || event.defaultPrevented || importFile.disabled) return;
    if (!uploadDialog.open && (state.view !== 'assets' || document.querySelector('dialog[open]'))) return;
    const editingText = event.target instanceof Element && (event.target.isContentEditable
      || event.target.matches('textarea, input:not([type=file]):not([type=checkbox]):not([type=radio]):not([type=button]):not([type=submit])'));
    if (editingText && (!uploadDialog.open || clipboard.getData('text/plain'))) return;
    const files = clipboard.files.length ? [...clipboard.files]
      : [...clipboard.items].filter(item => item.kind === 'file').map(item => item.getAsFile()).filter(Boolean);
    if (!files.length) return;
    event.preventDefault();
    finishClipboardRead();
    const reportError = uploadDialog.open ? showImportError : showToast;
    if (files.length > 1) return reportError('请每次粘贴一张图片。');
    let file = files[0];
    if (!file.type) {
      const extension = file.name.split('.').pop().toLowerCase();
      const type = imageTypes.find(mime => mime === 'image/' + (extension === 'jpg' ? 'jpeg' : extension));
      if (type) file = new File([file], file.name, {type});
    }
    if (!imageTypes.includes(file.type)) return reportError('请粘贴 PNG、JPEG 或 WebP 图片。');
    if (!uploadDialog.open) {
      importForm.reset();
      openImport();
    }
    selectPastedFile(file);
  });
  pasteButton.hidden = !navigator.clipboard?.read;
  pasteButton.addEventListener('click', async () => {
    const request = {};
    pendingPaste = request;
    pasteButton.disabled = importSubmit.disabled = true;
    importError.hidden = true;
    try {
      const items = await navigator.clipboard.read();
      if (pendingPaste !== request || !uploadDialog.open) return;
      const images = items.filter(item => item.types.some(type => type.startsWith('image/')));
      if (images.length > 1) return showImportError('请每次粘贴一张图片。');
      const type = images[0]?.types.find(type => imageTypes.includes(type));
      if (!type) return showImportError('请先复制一张 PNG、JPEG 或 WebP 图片。');
      const blob = await images[0].getType(type);
      if (pendingPaste === request && uploadDialog.open) {
        selectPastedFile(new File([blob], '剪贴板图片.' + type.split('/')[1], {type}));
      }
    } catch {
      if (pendingPaste === request && uploadDialog.open) showImportError('请在此窗口按 ⌘V 或 Ctrl+V 粘贴图片。');
    } finally {
      if (pendingPaste === request) finishClipboardRead();
    }
  });
  byId('upload-close').addEventListener('click', () => uploadDialog.close());
  uploadDialog.addEventListener('close', () => {
    if (uploadDialog.open) return;
    finishClipboardRead();
    stopRecognition();
    updatePreview(null);
  });
  uploadDialog.addEventListener('cancel', event => {
    if (importFile.disabled) event.preventDefault();
  });
  importForm.addEventListener('submit', async event => {
    event.preventDefault();
    if (importSubmit.disabled) return;
    const file = importFile.files[0];
    if (!file) {
      return showImportError('请先选择或粘贴一张图片。');
    }
    const tags = readTags();
    if (tags.has(UNCATEGORIZED)) {
      importError.textContent = '「待归类」会自动显示，请仅填写实际标签。';
      importError.hidden = false;
      return;
    }
    for (const checkbox of importCategories.querySelectorAll('input:checked')) tags.add(checkbox.value);
    const controls = [...importForm.elements, byId('upload-close')];
    for (const control of controls) control.disabled = true;
    importSubmit.textContent = '保存中…';
    importError.hidden = true;
    let created;
    try {
      created = await api('/api/assets/upload', {
        method: 'POST',
        body: {
          dataUrl: await readFileAsDataUrl(file),
          title: draftFields.title.value.trim() || file.name,
          prompt: draftFields.prompt.value,
          tags: [...tags],
          starred: byId('import-starred').checked,
          liked: byId('import-liked').checked,
        },
      });
    } catch (error) {
      importError.textContent = error.message;
      importError.hidden = false;
      return;
    } finally {
      for (const control of controls) control.disabled = false;
      importSubmit.textContent = '保存到资产库';
    }
    uploadDialog.close();
    importForm.reset();
    showToast('已保存到资产库');
    await loadAssets();
    await selectAsset(created.id);
  });
}

async function init() {
  const mixGroup = new URLSearchParams(location.search).get('mixGroup');
  if (mixGroup && /^[a-f\d-]{36}$/i.test(mixGroup)) {
    setMixPromptFilter(mixGroup);
    const url = new URL(location.href);
    url.searchParams.delete('mixGroup');
    history.replaceState(null, '', url);
  }
  if (location.hash === '#mix') { location.replace('/mix'); return; }
  bindEvents();
  const linkedPrompt = new URLSearchParams(location.search).get('promptId');
  if (location.hash === '#prompts' && linkedPrompt && /^[a-f\d-]{36}$/i.test(linkedPrompt)) {
    setMixPromptFilter('');
    switchView('prompts', false, linkedPrompt);
  } else if (location.hash) followViewHash();
  if (studioDraft) runStudioDrafts(studioDraft, false);
  renderStudioRecipes();
  await Promise.all([loadAssets(), loadJobs(), loadStylePresets()]);
  checkAuth(false);
}

init();

for (const id of ['studio-prompt','prompt-editor-text','import-prompt']) TextModels.attach(byId(id));

TextModels.initManager(openAssetPicker);
