'use strict';
const TextModels = (() => {
  const names = {model:'文字模特', scene:'文字场景', pose:'姿势＋表情', style:'文字风格'};
  function node(tag,text='') {
    const n=document.createElement(tag); n.textContent=text; return n;
  }
  function button(label,action) {
    const b=node('button',label); b.type='button'; b.className='ghost-btn small'; b.onclick=action; return b;
  }
  async function request(path,data) {
    const res=await fetch('/api/text-models'+path,data ? {method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify(data)} : {cache:'no-store'});
    const result=await res.json();
    if (!res.ok) throw Error(result.error || '操作失败');
    return result;
  }
  const listKind = kind => request('?kind='+encodeURIComponent(kind));
  function rowFor(item) {
    const row=node('section');
    const content=node('div');
    content.append(node('strong',item.title),node('div',item.dimensions.length+' 维 · '+item.dimensions.join(' / ')),
      node('p',item.identity));
    const pictures=node('div'), preview=node('div');
    pictures.className='material-source-images';
    const images=(item.sourceImages || []).filter(source=>source.id!==item.coverImage?.id);
    if (item.coverImage) images.unshift(item.coverImage);
    for (const source of images) {
      const link=node('a'), image=node('img');
      link.href=source.imageUrl;
      link.target='_blank'; link.rel='noopener';
      const label=source===item.coverImage?'配图':'来源图';
      link.title='查看'+label+' · '+source.title;
      image.src=source.imageUrl; image.loading='lazy'; image.decoding='async';
      image.alt=names[item.kind]+label+' · '+source.title;
      image.onerror=()=>link.replaceWith(node('small',label+'暂时无法读取'));
      link.append(image); pictures.append(link);
    }
    if (!images.length) pictures.append(node('small','暂无配图'));
    preview.className='material-model-preview';
    preview.append(pictures,content); row.append(preview);
    return row;
  }
  function snapshot(item) {
    return {id:item.id,kind:item.kind,previousTitle:item.title,previousBody:item.identity};
  }
  function open({kind,choose,edit}) {
    let active=kind || 'model', revision=0;
    const dialog=node('dialog'), head=node('header'), heading=node('strong');
    dialog.className='text-model-dialog'; dialog.setAttribute('aria-label','文字素材');
    head.append(heading,button('关闭',()=>dialog.close()));
    const selector=node('select'), name=node('input'), input=node('textarea');
    for (const [key,value] of Object.entries(names)) selector.add(new Option(value,key));
    selector.value=active; selector.hidden=!!kind; selector.setAttribute('aria-label','素材分类');
    name.placeholder='名称（可选）'; name.setAttribute('aria-label','素材名称'); name.maxLength=100;
    name.value=edit?.title || ''; input.rows=4; input.value=edit?.identity || '';
    input.setAttribute('aria-label','素材正文');
    const status=node('p'),list=node('div'), schema=node('p');
    status.setAttribute('role','status');
    async function refresh() {
      const stamp=++revision;
      heading.textContent=(edit?'编辑':'')+names[active];
      input.placeholder='粘贴完整 Prompt 或'+names[active]+'片段';
      list.replaceChildren();
      schema.textContent='';
      try {
        const {items,dimensions}=await listKind(active);
        if (revision!==stamp || !dialog.open) return;
        schema.textContent='可用维度 · '+dimensions.join(' / ')+'。只填写原文有依据的维度。';
        if (edit) return;
        for (const item of items) {
          const row=rowFor(item);
          if (choose) row.append(button('使用'+names[active],async e=>{
            const b=e.currentTarget; b.disabled=true;
            try { await choose(item); dialog.close(); } catch(err) {status.textContent=err.message;}
            finally {b.disabled=false;}
          }));
          list.append(row);
        }
      } catch(err) {if(revision===stamp) status.textContent=err.message;}
    }
    const save=button('保存修改',async ()=>{
      save.disabled=selector.disabled=true;
      status.textContent='正在保存…';
      try {
        const payload={kind:active,title:name.value,prompt:input.value};
        await request('/update',{...snapshot(edit),...payload});
        document.dispatchEvent(new CustomEvent('text-materials-changed',{detail:active}));
        dialog.close();
      } catch(err) {status.textContent=err.message;}
      finally {save.disabled=selector.disabled=false;}
    });
    selector.onchange=()=>{active=selector.value; status.textContent=''; refresh();};
    dialog.append(head,selector);
    if (edit) dialog.append(schema,name,input,save);
    dialog.append(status,list);
    dialog.onclose=()=>dialog.remove(); document.body.append(dialog); dialog.showModal(); refresh();
  }
  const statusCache = new Map();
  const pending = new Map();
  function readStatus(prompt,sourceKey) {
    if (!statusCache.has(sourceKey)) {
      if (statusCache.size>=100) statusCache.delete(statusCache.keys().next().value);
      const query=request('/status',{prompt,sourceKey}).then(result=>new Set(result.saved));
      statusCache.set(sourceKey,query);
      query.catch(()=>{if(statusCache.get(sourceKey)===query)statusCache.delete(sourceKey);});
    }
    return statusCache.get(sourceKey);
  }
  function refreshControls() {
    for (const control of document.querySelectorAll('.material-quick')) control.refresh();
  }
  function assetFavorites(asset) {
    const prompt = asset.prompt || '', sourceKey = 'asset:' + asset.id;
    const wrap=node('span'), message=node('span');
    wrap.className='material-quick';
    message.setAttribute('role','status');
    let revision=0, saved=new Set(), loading=true;
    const buttons=new Map();
    function paint() {
      for (const [kind,b] of buttons) {
        const busy=pending.get(kind+'\n'+sourceKey), exists=saved.has(kind);
        b.textContent=busy || (exists?'✓ 已收藏':'收藏')+names[kind];
        b.title=(exists?'点击取消收藏':'收藏')+names[kind];
        b.disabled=loading || !!busy || (!exists && !prompt.trim());
        b.classList.toggle('material-saved',exists);
        b.setAttribute('aria-pressed',String(exists));
      }
    }
    for (const kind of Object.keys(names)) {
      const b=button('',async ()=>{
        const key=kind+'\n'+sourceKey;
        if (pending.has(key)) return;
        const remove=saved.has(kind);
        pending.set(key,remove?'取消中…':'提取中…');
        message.textContent=''; refreshControls();
        try {
          await request(remove?'/unstar':'',{kind,prompt,title:asset.title,sourceKey});
          if (remove) saved.delete(kind); else saved.add(kind);
          document.dispatchEvent(new CustomEvent('text-materials-changed',{detail:kind}));
        } catch(err) {message.textContent=err.message;}
        finally {pending.delete(key);refreshControls();}
      });
      buttons.set(kind,b); wrap.append(b);
    }
    wrap.append(message);
    wrap.refresh=async ()=>{
      const stamp=++revision;
      loading=true;
      paint();
      try {
        const result=await readStatus(prompt,sourceKey);
        if(stamp===revision) saved=new Set(result);
      } catch(err) {if(stamp===revision)message.textContent=err.message;}
      finally {if(stamp===revision){loading=false;paint();}}
    };
    wrap.refresh();
    return wrap;
  }
  function invalidate() {statusCache.clear(); refreshControls();}
  document.addEventListener('text-materials-changed',invalidate);
  if ('BroadcastChannel' in window) {
    const channel=new BroadcastChannel('studio-text-models');
    document.addEventListener('text-materials-changed',e=>{
      if(e.detail==='model') channel.postMessage('refresh');
    });
  }
  window.addEventListener('focus',invalidate);

  function attach(field) {
    const controls=node('div');
    controls.append(button('选用文字片段',()=>open({choose:async item=>{
      const original=field.value, result=await request('/compose',{id:item.id,kind:item.kind,prompt:original});
      if(field.value!==original) throw Error('正文已更新，请重新选择');
      field.value=result.prompt; field.dispatchEvent(new Event('input',{bubbles:true}));
    }})));
    field.after(controls);
  }
  function initManager(pickAsset) {
    const bar=document.getElementById('material-sections');
    if (!bar) return;
    const panel=document.getElementById('materials-panel'), queue=document.querySelector('.prompt-library-layout');
    const list=document.getElementById('materials-list'), search=document.getElementById('materials-search');
    const status=document.getElementById('materials-status');
    let kind='',items=[],revision=0;
    async function changeCover(item,assetId) {
      try {
        await request('/cover',{kind:item.kind,id:item.id,assetId,previousAssetId:item.coverImage?.id || null});
        document.dispatchEvent(new CustomEvent('text-materials-changed',{detail:item.kind}));
      } catch(err) {status.textContent=err.message;}
    }
    function draw() {
      const q=search.value.trim().toLocaleLowerCase();
      list.replaceChildren();
      for (const item of items.filter(i=>(i.title+' '+i.identity).toLocaleLowerCase().includes(q))) {
        const row=rowFor(item);
        if (kind==='model') {
          row.append(button('用于混搭',()=>location.assign('/mix?model='+encodeURIComponent(item.id))));
        }
        row.append(button(item.coverImage?'更换配图':'选择配图',()=>pickAsset(asset=>changeCover(item,asset.assetId))));
        if (item.coverImage) row.append(button('移除配图',()=>changeCover(item,null)));
        row.append(button('编辑',()=>open({kind,edit:item})),button('删除',async e=>{
          if (!window.confirm('删除「'+item.title+'」？')) return;
          const b=e.currentTarget; b.disabled=true;
          try { await request('/remove',snapshot(item)); document.dispatchEvent(new CustomEvent('text-materials-changed',{detail:item.kind})); }
          catch(err) {status.textContent=err.message;b.disabled=false;}
        }));
        list.append(row);
      }
      status.textContent=list.childElementCount ? '' : q?'没有匹配的文字素材':'还没有收藏的'+names[kind]+'。';
    }
    async function refresh() {
      const stamp=++revision;
      if (!kind) return;
      try {
        const result=await listKind(kind);
        if(stamp!==revision) return;
        items=result.items; draw();
      } catch(err) {if(stamp===revision) status.textContent=err.message;}
    }
    function select(next) {
      kind=next; revision++; queue.hidden=!!kind; panel.hidden=!kind;
      for(const b of bar.querySelectorAll('button')) b.setAttribute('aria-pressed',String(b.dataset.section===kind));
      const url = new URL(location.href);
      if (kind) {
        url.searchParams.set('section',kind);
        url.searchParams.delete('promptId');
      }
      else url.searchParams.delete('section');
      if (url.href !== location.href) history.replaceState(null,'',url);
      if (!kind) return;
      search.value='';items=[];list.replaceChildren();status.textContent='读取中…';
      refresh();
    }
    for(const [key,label] of Object.entries({'':'待拍 Prompt',...names})) {
      const b=button(label,()=>select(key)); b.dataset.section=key;bar.append(b);
    }
    search.oninput=draw;
    document.addEventListener('text-materials-changed',e=>{if(e.detail===kind)refresh();});
    document.addEventListener('prompt-queue-requested',()=>select(''));
    const query = new URLSearchParams(location.search);
    const section = query.get('section');
    select(location.hash==='#prompts' && Object.hasOwn(names,section) && !query.has('promptId') ? section : '');
  }
  return {open,attach,button,assetFavorites,names,initManager};
})();
