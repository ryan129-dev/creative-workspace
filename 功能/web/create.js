'use strict';

const $ = id => document.getElementById(id);
const sourceLabels = {liked:'我的喜欢', starred:'已标星', all:'全部资产'};
const levelLabels = {close:'保守', free:'自由', bold:'大胆'};
const icons = {
  aperture:'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0 M14.3 8l-3.4-5.9 M16.6 12l3.5-6 M14.3 16h6.8 M9.7 16l3.4 5.9 M7.4 12l-3.5 6 M9.7 8H2.9 M9.7 8h4.6l2.3 4-2.3 4H9.7l-2.3-4z',
  tray:'M3 14l3-10h12l3 10v6H3z M3 14h5l2 3h4l2-3h5',
  external:'M6 18 18 6M7 6h11v11',
  refresh:'M20 10a8 8 0 0 0-13-4l-3 3m0-5v5h5M4 14a8 8 0 0 0 13 4l3-3m0 5v-5h-5',
  left:'m15 6-6 6 6 6', right:'m9 6 6 6-6 6',
  close:'M6 6l12 12M18 6 6 18',
  copy:'M9 9h11v12H9z M15 6V3H4v12h2',
  text:'M6 3h9l4 4v14H6z M9 11h7m-7 4h6M14 3v5h5'
};
function node(tag, text='', cls='') {
  const n=document.createElement(tag);
  n.textContent=text;
  if (cls) n.className=cls;
  return n;
}
function icon(name, el=node('i')) {
  el.dataset.icon=name;
  el.setAttribute('aria-hidden','true');
  el.innerHTML='<svg viewBox="0 0 24 24"><path d="'+icons[name]+'"/></svg>';
  return el;
}
document.querySelectorAll('[data-icon]').forEach(el=>icon(el.dataset.icon,el));
function button(text, action, cls, glyph) {
  const b=node('button',text,cls);
  b.type='button';
  if (glyph) b.prepend(icon(glyph));
  b.addEventListener('click',action);
  return b;
}
function link(label, href, cls) {
  const a=node('a',label,cls); a.href=href; return a;
}
function photo(url,alt='') {
  const img=new Image();
  img.alt=alt;
  img.loading='lazy';
  img.decoding='async';
  img.src=url;
  return img;
}
const assetUrl=id=>'/api/assets/'+encodeURIComponent(id)+'/image';
const pad=n=>String(n).padStart(2,'0');
const params=new URLSearchParams(location.search);
let selected=params.get('id')||'', batchItems=[], outputs={}, receipt;
let historyVersion=0, polling;
async function api(suffix) {
  const res=await fetch('/api/create/requests'+suffix,{cache:'no-store'});
  if (!res.ok) throw new Error('暂时无法读取历史记录');
  return res.json();
}
function display(title,content,actions=[],image=null) {
  const body=$('viewerContent');
  body.className=image?'split':'';
  body.replaceChildren();
  if (image) {
    const wrap=node('div','','photo');
    const img=photo(image,title);
    img.onclick=()=>body.classList.toggle('zoom');
    img.onerror=()=>wrap.replaceChildren(node('span','暂时无法读取图片','placeholder'));
    wrap.append(img);body.append(wrap);
  }
  body.append(content);
  $('viewerTitle').textContent=title;
  $('viewerActions').replaceChildren(...actions);
  $('viewer').showModal();
  body.scrollTop=0;
}
function copyButton(prompt) {
  const b=button('复制',async()=>{
    try {await navigator.clipboard.writeText(prompt);b.textContent='已复制';}
    catch {b.textContent='请手动复制';}
    setTimeout(()=>b.replaceChildren(icon('copy'),'复制'),2200);
  },'copy','copy');
  b.title='复制完整提示词';
  return b;
}
function queueLink(item) {
  return link('去待拍 ↗','/?promptId='+encodeURIComponent(item.promptId)+'#prompts');
}
function drawResults(batch) {
  const result=receipt.result;
  const grid=$('drafts');
  $('batchTitle').textContent=levelLabels[batch.level]+' · '+result.items.length+' 条';
  const generated=result.items.filter(item=>outputs[item.promptId]?.assetId).length;
  const pending=result.items.filter(item=>outputs[item.promptId]?.queueState==='pending').length;
  $('saved').textContent=[sourceLabels[batch.source],generated && generated+' 张成片',pending && pending+' 条待拍']
    .filter(Boolean).join(' · ');
  grid.classList.toggle('single',result.items.length===1);
  grid.replaceChildren();
  result.items.forEach((item,i)=>{
    const state=outputs[item.promptId]||{};
    const image=state.assetId?assetUrl(state.assetId):null;
    const title=item.title.replace(/^(?:保守|自由|大胆) \d{2} · /,'');
    const card=node('article','','draft');
    const text=node('div','','draftText');
    const open=()=>{
      const actions=[copyButton(item.prompt)];
      if (state.queueState==='pending') actions.push(queueLink(item));
      if (state.assetId) {
        const original=link('查看原图 ↗',assetUrl(state.assetId),'outline');
        original.target='_blank';original.rel='noopener';actions.push(original);
      }
      display(item.title,node('pre',item.prompt),actions,image);
    };
    if (image) {
      const preview=button('',open,'shot');
      preview.setAttribute('aria-label','查看'+title+'和完整提示词');
      const img=photo(image);
      img.onerror=()=>{preview.remove();card.classList.add('noShot');};
      preview.append(img,node('span','成片'));
      card.append(preview);
    } else card.classList.add('noShot');
    const head=node('div');
    const who=item.modelTitle||(item.castKey?'模特 '+item.castKey:'');
    const tag=[pad(i+1),who,state.queueState==='removed'?'已移出待拍':''].filter(Boolean).join(' · ');
    head.append(node('small',tag),node('h3',title));
    const actions=node('div','','actions');
    actions.append(button('提示词',open,'','text'));
    if (state.queueState==='pending') actions.append(queueLink(item));
    actions.append(copyButton(item.prompt));
    text.append(head);
    if (item.concept) text.append(node('p',item.concept));
    text.append(actions);card.append(text);grid.append(card);
  });
  $('warnings').textContent=(result.warnings||[]).join(' ');
  $('warnings').hidden=!$('warnings').textContent;
  $('output').hidden=false;
}

function selectBatch(id) {
  selected=id;
  history.replaceState(null,'','/create?id='+encodeURIComponent(id));
  batchInfo('正在读取历史记录…');
  syncBatches();
}
function drawBatches() {
  const list=$('batches');
  $('historyTools').hidden=!batchItems.length;
  const signature=JSON.stringify([selected,batchItems]);
  if (list.dataset.signature===signature) return;
  const scroll=list.scrollLeft;
  const focus=document.activeElement?.dataset.requestId;
  const last=list.querySelector('[aria-pressed=true]')?.dataset.requestId;
  list.dataset.signature=signature;
  list.replaceChildren();
  for (const item of batchItems) {
    const b=button('',()=>selectBatch(item.requestId));
    b.dataset.requestId=item.requestId;
    b.setAttribute('aria-pressed',String(item.requestId===selected));
    const ts=new Date(item.createdAt);
    const time=pad(ts.getMonth()+1)+'/'+pad(ts.getDate())+' '+pad(ts.getHours())+':'+pad(ts.getMinutes());
    const status={running:'处理中',queued:'排队中',failed:'未完成',completed:item.saved<item.count?item.saved+'/'+item.count:'完成'}[item.status];
    b.title=[item.label,time,sourceLabels[item.source]].filter(Boolean).join(' · ');
    const meta=node('small',time);
    meta.append(node('span',status,['running','queued'].includes(item.status)?'live':''));
    b.append(node('b',levelLabels[item.level]+' · '+item.count+' 条'),meta);
    list.append(b);
  }
  list.scrollLeft=scroll;
  const active=list.querySelector('[aria-pressed=true]');
  if (active && last!==selected) {
    const a=active.getBoundingClientRect(),p=list.getBoundingClientRect();
    if (a.left<p.left || a.right>p.right) list.scrollLeft+=a.left-p.left-4;
  }
  if(focus) [...list.children].find(b=>b.dataset.requestId===focus)?.focus({preventScroll:true});
  historyArrows();
}
function historyArrows() {
  const list=$('batches');
  $('backBatch').disabled=list.scrollLeft<3;
  $('nextBatch').disabled=list.scrollLeft+list.clientWidth>=list.scrollWidth-3;
}
function batchInfo(message,error=false) {
  $('batchInfo').hidden=!message;
  $('batchInfo').classList.toggle('error',error);
  $('batchInfo').textContent=message;
  if (message) $('output').hidden=true;
}

async function syncBatches() {
  clearTimeout(polling);
  const v=++historyVersion;
  let delay=0;
  $('refresh').disabled=true;
  try {
    const id=selected;
    const data=await api(id?'?id='+encodeURIComponent(id):'');
    if (v!==historyVersion) return;
    $('syncStatus').hidden=true;
    batchItems=data.items;
    if (batchItems.some(b=>['running','queued'].includes(b.status))) delay=1800;
    if (!id && batchItems.length) return selectBatch(batchItems[0].requestId);
    drawBatches();
    if (!id) {batchInfo('还没有历史记录。');return;}
    const batch=batchItems.find(b=>b.requestId===id);
    if (!batch) {batchInfo('未找到这批记录，请选择其他批次。',true);return;}
    if (batch.status==='queued'||batch.status==='running') {
      batchInfo(batch.status==='queued'?'已排队。':'本批次正在处理中。');
      return;
    }
    if (receipt?.requestId!==id) {
      const details=await api('/'+encodeURIComponent(id));
      if (v!==historyVersion) return;
      receipt=details;
    }
    if (receipt.status==='completed') {
      batchInfo('');
      const states=data.outputs||{};
      if ($('output').hidden || $('output').dataset.id!==id || JSON.stringify(outputs)!==JSON.stringify(states)) {
        outputs=states;drawResults(batch);$('output').dataset.id=id;
      }
    } else batchInfo(receipt.error||'本批次未完成。',true);
  } catch {
    if (v!==historyVersion) return;
    if ($('output').hidden) batchInfo('');
    $('syncStatus').textContent='暂时无法读取历史记录，正在重新连接…';
    $('syncStatus').hidden=false;
    delay=4500;
  } finally {
    if (v===historyVersion) {
      $('refresh').disabled=false;
      if (delay) polling=setTimeout(syncBatches,delay);
    }
  }
}

$('close').onclick=()=>$('viewer').close();
$('viewer').onclick=e=>{if(e.target===$('viewer')) $('viewer').close();};
$('viewer').onclose=()=>$('viewerContent').replaceChildren();
$('backBatch').onclick=()=>$('batches').scrollBy({left:-290,behavior:'smooth'});
$('nextBatch').onclick=()=>$('batches').scrollBy({left:290,behavior:'smooth'});
$('batches').onscroll=historyArrows;
window.addEventListener('resize',historyArrows);
if (params.get('model')) {
  location.replace('/mix?model='+encodeURIComponent(params.get('model')));
} else {
  $('refresh').onclick=syncBatches;
  document.addEventListener('visibilitychange',()=>{if(!document.hidden) syncBatches();});
  window.addEventListener('pageshow',e=>{if(e.persisted) syncBatches();});
  syncBatches();
}
