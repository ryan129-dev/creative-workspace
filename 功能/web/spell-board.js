'use strict';

const SpellBoard = (() => {
  const get = id => document.getElementById('spell-' + id);
  const dialog = document.getElementById('spell-board');
  const sessions = new Map();
  let current;
  let pollTimer;
  const direction = '把下面的原创短剧拍成一张横向 16:9 的四格电影分镜图。参考图确定人物面貌、衣装、法器、法相、空间关系与色调。剧本决定每一格的事件、动作和物件状态。左上、右上、左下、右下按叙事顺序，严格两列两行等大画幅，细窄边界，不画文字、字幕、编号或对白框。各格各定格一个不同动作，依次建立空间、看清转折、展示施法后果、安静收尾。根据剧情自然改变景别，可以在转折处特写手与法器。神修在场时以画面中轴为主。巨神的眉眼、肩线与手势保持可辨。准确交代光的起灭、传导方向与物件位置变化。';

  function supports(item) {
    return Boolean(item && (item.tags?.includes('神祇') || /神祇|法相/.test(item.title || '') ||
      /神祇属性[：:]|法相虚影[：:]|巨大.{0,3}法相/.test(item.prompt || '')));
  }
  function save(s) {
    const {ref,script,jobId,resultId,resultScript} = s;
    try {localStorage.setItem(s.key,JSON.stringify({ref,script,jobId,resultId,resultScript}));}
    catch { /* This session stays available in memory. */ }
  }
  function render(s) {
    if (s!==current || !dialog.open) return;
    const busy=Boolean(s.busy || s.jobId);
    const ref=get('reference');
    ref.hidden=!s.ref;
    if(s.ref) {if (ref.getAttribute('src')!==s.ref.previewUrl) ref.src=s.ref.previewUrl;ref.alt=s.ref.label;}
    else ref.removeAttribute('src');
    get('choose').textContent=s.ref?'更换参考图':'选择参考图';
    get('choose').disabled=busy;
    if(get('script').value!==s.script)get('script').value=s.script;
    get('script').disabled=busy;
    get('write').disabled=busy || !s.ref;
    get('generate').disabled=busy || !s.ref;
    get('generate').textContent=s.script.trim()?(s.resultId?'按当前剧本再生成':'生成四格分镜'):'编剧本并生成分镜';
    get('status').textContent=s.message || (!s.ref?'先从资产库选一张参考图。':
      s.resultId && s.script!==s.resultScript?'剧本已修改，下方是上一版成片。':'');
    get('result').hidden=!s.resultId;
    if(s.resultId){
      const url='/api/assets/'+encodeURIComponent(s.resultId)+'/image';
      if(get('output').getAttribute('src')!==url)get('output').src=url;
      get('full').href=url;
    }
  }
  async function write(s) {
    const prompt='根据提供的参考图，现编一场原创东方仙侠短戏。先看图，选其中真实可见的一件物品或一个关系作为剧情转折。故事必须有一个具体阻碍、人物的一次小选择和可见后果；体现克制施法、华丽属性动效以及巨大神祇的压迫感。第一行给短片名，后面用四个连贯的动作段落写出可以拍出来的剧本，约180至300字。相邻段落的道具、能量和手势保持连续。只从参考图中的角色、法器和环境发展事件；提示词与图像不一致时以图像为准。直接给剧本正文，不写制作参数或点评。\n本场参考图：'+s.ref.label;
    const res=await api('/api/studio/text',{method:'POST',body:{recipe:'basic-text',inputMode:'image-to-text',prompt,references:[{kind:'asset',assetId:s.ref.assetId}]}});
    if(!res.text?.trim())throw Error('没有收到剧本正文，请重试。');
    s.script=res.text.trim(); save(s);
  }
  function schedule(s,delay=1800) {
    if(current!==s || !dialog.open || !s.jobId) return;
    clearTimeout(pollTimer);
    pollTimer=setTimeout(()=>check(s),delay);
  }
  async function check(s) {
    const id=s.jobId;
    if(!id)return;
    try{
      const job=await api('/api/jobs/'+encodeURIComponent(id));
      if(s.jobId!==id)return;
      if(job.assetId && ['completed','partial'].includes(job.status)){
        s.resultId=job.assetId;s.resultScript=s.script;s.jobId='';s.message='分镜已入库。可以改剧本再生成一版。';
      } else if(['queued','running'].includes(job.status)){
        s.message=job.status==='queued'?'分镜已排队…':'正在用剧本和参考图绘制四格分镜…';schedule(s);
      } else {s.jobId='';s.message=job.error || '生成未完成，请查看任务中心。';}
    }catch(e){
      if(s.jobId!==id)return;
      if(e.status===404){s.jobId='';s.message='找不到这次任务。';}
      else{s.message='暂时无法读取进度，正在重试…';schedule(s,4000);}
    }
    save(s);render(s);
  }
  async function run(generate) {
    const s=current;
    if (!s?.ref || s.busy || s.jobId) return;
    if(!generate && s.script.trim() && !confirm('重新编写会替换当前剧本，继续吗？'))return;
    s.busy=true;
    try{
      if(!generate || !s.script.trim()){
        s.message='正在看参考图编剧本…';render(s);await write(s);
        s.message='剧本已写好，可以直接修改。';
      }
      if(generate){
        s.message='正在提交分镜…';render(s);
        const job=await registerStudioImage({inputMode:'image-to-image',recipe:'basic-image',
          references:[{kind:'asset',assetId:s.ref.assetId}],prompt:s.script.split('\n')[0].slice(0,65)+' · 四格分镜\n'+direction+'\n\n剧本\n'+s.script}, 'image-studio.pending-image.'+s.key);
        s.jobId=job.id;s.message='分镜已提交。';save(s);schedule(s,100);
      }
    }catch(e){s.message=e.message;}
    finally{s.busy=false;render(s);}
  }
  get('choose').onclick=()=>{
    const s=current;
    openAssetPicker(picked=>{
      if(!picked || s.busy || s.jobId)return;
      if(s.ref?.assetId!==picked.assetId){s.resultId='';s.resultScript='';}
      s.ref={assetId:picked.assetId,label:picked.label,previewUrl:picked.previewUrl};
      s.message='';save(s);render(s);
    });
  };
  get('script').oninput=()=>{current.script=get('script').value;current.message='';save(current);render(current);};
  get('generate').onclick=()=>run(true);
  get('write').onclick=()=>run(false);
  get('close').onclick=()=>dialog.close();
  dialog.onclose=()=>clearTimeout(pollTimer);
  function open(item,ref){
    const key='studio.spell-script.v1.'+(ref?'asset.':'prompt.')+item.id;
    if(!sessions.has(key)){
      let saved={};try{saved=JSON.parse(localStorage.getItem(key)) || {};}catch{}
      sessions.set(key,{key,item,ref:saved.ref || ref,script:saved.script || '',jobId:saved.jobId || '',
        resultId:saved.resultId || '',resultScript:saved.resultScript || '',busy:false,message:''});
    }
    current=sessions.get(key);get('source').textContent=item.title;
    dialog.showModal();render(current);schedule(current,100);
  }
  return {supports,open};
})();
