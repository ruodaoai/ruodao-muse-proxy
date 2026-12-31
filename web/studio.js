'use strict';
const $ = id => document.getElementById(id);
const host = window.ruodao;
const esc = s => String(s ?? '').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const stamp = t => new Date(t*1000).toLocaleString('zh-CN',{hour12:false});
let server, accounts=[], selected='', tab='browser', epoch=0, sorting=false, busy=false, timer, noteTimer, loginTimer, videoUrl, profilesRoot='', groups=[], groupId='', autoRoute=true, fixedAccount='', routingSupported=false;
const current = () => accounts.find(a=>a.id===selected);
const waiting = a => Boolean((a.hold_until && !a.review_due) || a.video_cooldown_left>0);
const state = a => waiting(a)?'已暂停':a.ok===false?'登录失效':a.review_due?'待复核额度':!a.enabled?'未启用':!a.available?'会话不可用':a.busy?'使用中':providerOf(a)!=='muse'?'已启用':autoRoute?'自动池 · 可用':a.id===fixedAccount?'固定账号':'可用';
const route = id => '/admin/accounts/'+encodeURIComponent(id);
const groupRoute = id => '/admin/groups/'+encodeURIComponent(id);
const PROVIDERS={muse:{name:'Muse',url:'https://muse.ai/'},chatgpt:{name:'ChatGPT',url:'https://chatgpt.com/'},claude:{name:'Claude',url:'https://claude.ai/'},gemini:{name:'Gemini',url:'https://gemini.google.com/'},deepseek:{name:'DeepSeek',url:'https://chat.deepseek.com/'},kimi:{name:'Kimi',url:'https://www.kimi.com/'},grok:{name:'Grok',url:'https://grok.com/'},custom:{name:'自定义',url:''}};
const providerOf = a => (a && a.provider) || 'muse';
const providerName = a => (PROVIDERS[providerOf(a)] || {}).name || providerOf(a);
const siteUrlOf = a => (a && a.site_url) || ((PROVIDERS[providerOf(a)] || {}).url) || '';
function fillProviders(sel, value){
  if(!sel)return;
  sel.replaceChildren(...Object.entries(PROVIDERS).map(([id,p])=>new Option(p.name,id)));
  sel.value=PROVIDERS[value]?value:'muse';
}
function syncSiteRow(sel, row, input, locked=false){
  if(!sel||!row)return;
  const custom=sel.value==='custom';
  row.hidden=!custom;
  if(input){
    input.disabled=!!locked;
    if(custom&&!input.value)input.value='https://';
  }
}
function siteUrlFor(sel, input){
  const p=sel?.value||'muse';
  if(p==='custom'){
    const u=(input?.value||'').trim();
    if(!/^https:\/\/[^\s]+$/i.test(u))throw Error('自定义站点地址需以 https:// 开头');
    return u;
  }
  return (PROVIDERS[p]||{}).url||'';
}
async function pickDir(id, title){
  const input=$(id);if(!input)return;
  if(!host||!host.dialog||typeof host.dialog.chooseDirectory!=='function'){notify('当前环境不支持选择文件夹，请手工输入绝对路径');return}
  try{
    const raw=await host.dialog.chooseDirectory(input.value.trim()||profilesRoot||'', title||'选择保存目录');
    const picked=typeof raw==='string'?raw:(raw&&(raw.path||raw.filePath||raw.dir)||'');
    if(picked)input.value=picked;
  }catch(e){notify(e.message||'选择文件夹失败')}
}
async function serviceCommand(name){
  const result=await host.command.run('com.ruodao.muse-proxy.'+name,{},name==='setup'?1800000:name==='status'?30000:150000);
  const line=result.stdout?.trim().split(/\r?\n/).reverse().find(l=>l.trim().startsWith('{'));
  if(!line)throw Error('本机服务没有返回结果，请检查运行日志');
  const data=JSON.parse(line);
  if(data.state==='failed')throw Error(data.error||data.message||'服务操作失败');
  return data;
}
async function ensureServer(){
  if(server)return server;
  let st=await serviceCommand('status').catch(()=>null);
  if(!st?.server?.managed||!st?.server?.running){
    await serviceCommand('start').catch(()=>null);
    st=await serviceCommand('status').catch(()=>null);
  }
  if(st?.server?.managed&&st?.server?.running){server=st.server;return server;}
  return null;
}
function settingsState(){
  $('serviceState').textContent=server?'运行中 · '+server.port:'未连接';
  $('saveRoot').disabled=!server||savingRoot;
  $('rootResult').className='';
  $('rootResult').textContent=server?'当前目录 · '+profilesRoot:'请先启动本机服务，再保存目录。';
  for(const b of document.querySelectorAll('[data-service]')){
    b.disabled=b.dataset.service==='start'?!!server:!server&&['restart','stop','register'].includes(b.dataset.service);
  }
}
function openSettings(){
  if(savingRoot){$('settingsDlg').showModal();return}
  $('acctRoot').value=profilesRoot;
  $('serviceResult').textContent='';
  $('logs').open=false;
  settingsState();
  $('settingsDlg').showModal();
  $('autoStart').disabled=true;
  host.storage.get('startup').then(v=>{$('autoStart').checked=v?.autoStart!==false;$('autoStart').disabled=false})
    .catch(e=>$('serviceResult').textContent=e.message);
}
$('autoStart').onchange=async()=>{
  const box=$('autoStart');
  try{await host.storage.set('startup',{autoStart:box.checked});$('serviceResult').textContent='启动偏好已保存'}
  catch(e){box.checked=!box.checked;$('serviceResult').textContent=e.message}
};
$('resetRoot').onclick=()=>{$('acctRoot').value='';$('rootResult').textContent='点击保存目录后恢复程序默认位置'};
let savingRoot=false,unifiedSupported=false;
$('rootForm').onsubmit=async e=>{
  e.preventDefault();const out=$('rootResult'),btn=$('saveRoot');if(btn.disabled)return;
  savingRoot=true;btn.disabled=true;out.className='';out.textContent='正在检查目录并迁移账号环境…';
  stopBrowser();if(isoState.open||isoState.key)closeIsoActive(true);
  try{
    if(!unifiedSupported)throw Error('本机服务仍是旧版本，请在下方重启服务后再保存');
    const saved=await api('/admin/settings',{profiles_root:$('acctRoot').value.trim(),unify:true},'PUT');
    if(!saved.unified)throw Error('本机服务仍是旧版本，请在下方重启服务后再保存');
    profilesRoot=saved.profiles_root;$('acctRoot').value=profilesRoot;
    out.className='success';out.textContent=`已保存 · ${profilesRoot} · 已迁移 ${saved.moved} 个账号环境`;
  }catch(err){out.className='failure';out.textContent=err.message}
  finally{savingRoot=false;btn.disabled=!server}
  try{await load()}catch(err){$('serviceResult').textContent='刷新账号列表失败 · '+err.message}
};
$('logs').ontoggle=()=>{if($('logs').open)document.querySelector('[data-service=log]').click()};
async function manageService(action){
  const out=$('serviceResult');
  if(action==='log'){
    try{const data=await serviceCommand('log');$('logText').textContent=[data.serverLog,data.installLog].filter(Boolean).join('\n')||'暂无日志'}
    catch(e){$('logText').textContent=e.message}return;
  }
  if(busy||savingRoot)return void(out.textContent='请等待当前操作完成');
  for(const b of document.querySelectorAll('[data-service]'))b.disabled=true;
  $('saveRoot').disabled=true;out.textContent='正在执行…';
  try{
    const data=await serviceCommand(action);
    if(action==='register'){
      if(!data.provider)throw Error('没有拿到供应商配置');
      if(window.codex?.saveCustomModel)await window.codex.saveCustomModel(data.provider);
      else await host.bridge.invoke('saveCustomModel',[data.provider]);
    }
    if(action==='setup')await serviceCommand('start');
    await boot();
    out.textContent=({setup:'已安装并启动服务',restart:'服务已重启',start:'服务已启动',stop:'服务已停止',register:'已接入若道 Agent'})[action];
  }catch(err){out.textContent=err.message}
  finally{settingsState()}
}
function openAdmin(){
  if(!$('adminDlg'))return;
  if(!server)return openSettings();
  $('adminFrame').src='admin.html?base='+encodeURIComponent(server.baseUrl)+'#key='+encodeURIComponent(server.apiKey);
  if(!$('adminDlg').open)$('adminDlg').showModal();
}
async function deleteAccountById(id){
  const a=accounts.find(x=>x.id===id);if(!a)return;
  if(!confirm(`确定删除账号「${a.label}」？\n独立浏览器环境目录会保留（可在账号设置里勾选同时删除环境目录）。\n此操作不可撤销。`))return;
  const res=await api(route(id)+'?purge_profile=false',null,'DELETE');
  if(selected===id)selected='';
  notify(res.profile_removed?'账号与环境目录已删除':'账号已删除，环境目录已保留');
  await load();
}
function notify(text){
  const d=$('proxy').open?$('proxy'):document.querySelector('dialog[open]');
  if(d){
    let p=d.querySelector('.error');
    if(!p){p=document.createElement('p');p.className='error';p.style.color='#b83a25';d.append(p)}p.textContent=text;return;
  }
  $('notice').textContent=text; $('notice').hidden=false;clearTimeout(noteTimer);noteTimer=setTimeout(()=>$('notice').hidden=true,5000);
}
function guard(fn){return async e=>{try{await fn(e)}catch(error){notify(error.message)}}}
async function api(path, data, method, binary=false){
  if(!server)throw Error('请先连接本机 Muse 服务');
  const r=await fetch(server.baseUrl+path,{method:method||(data?'POST':'GET'),headers:{Authorization:'Bearer '+server.apiKey,...(data?{'Content-Type':'application/json'}:{})},body:data?JSON.stringify(data):undefined,cache:'no-store',redirect:'error'});
  if(binary&&r.ok)return r.blob();
  const v=await r.json().catch(()=>{throw Error('本机服务响应异常 · HTTP '+r.status)});if(!r.ok)throw Error(v.error?.message || (typeof v.detail==='string'?v.detail:v.detail?.[0]?.msg||'请求失败 HTTP '+r.status));return v;
}
async function download(path,name){
  if(!server)throw Error('请先连接本机 Muse 服务');
  const r=await fetch(server.baseUrl+path,{headers:{Authorization:'Bearer '+server.apiKey},cache:'no-store'});
  if(!r.ok){let m='导出失败 HTTP '+r.status;try{const v=await r.json();m=typeof v.detail==='string'?v.detail:v.error?.message||m}catch{}throw Error(m)}
  const blob=await r.blob(),url=URL.createObjectURL(blob),a=document.createElement('a');
  const cd=r.headers.get('content-disposition')||'',fn=/filename="?([^";]+)"?/.exec(cd)?.[1]||name;
  a.href=url;a.download=fn;document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),3000);
}
const checkingIds=new Set();
let loadSeq=0;
async function load(prefer=selected){
  const seq=++loadSeq,previous=selected;
  const [data,pool,settings,groupData]=await Promise.all([api('/admin/accounts'),api('/admin/proxy/nodes'),api('/admin/settings'),api('/admin/groups?summary=true').catch(()=>null)]);
  if(seq!==loadSeq)return;
  unifiedSupported=!!settings.unified_supported;
  routingSupported=typeof settings.auto_switch==='boolean';
  autoRoute=settings.auto_switch!==false;fixedAccount=settings.current_account_id||'';
  accounts=data.accounts;nodes=pool;profilesRoot=settings.profiles_root||'';
  groups=groupData?.groups||[];
  if(!groupId||!groups.some(g=>g.id===groupId))groupId=groups[0]?.id||'';
  if(previous!==selected)prefer=selected;
  selected=accounts.find(a=>a.id===prefer)?.id||accounts.find(a=>a.enabled)?.id||accounts[0]?.id||'';
  $('dot').className='ok';$('service').textContent='本机服务 · '+server.port;
  await render();
}
function empty(title,body,button=''){
  $('view').innerHTML=`<div class="empty"><div class="logo">M</div><h2>${esc(title)}</h2><p>${esc(body)}</p>${button}</div>`;
}
let records={}, jobs=[], thread='', owner='', taskView=false, filming=false;
function messages(t){
  const old=t?.snapshot||[], local=t?.rows||[];
  if(!old.length||!local.length)return old.length?old:local;
  // 找到共同的连续消息段，保留官网之前的历史和未同步的本地回复。
  const eq=(a,b)=>a.role===b.role&&a.content===b.content&&!a.error&&!b.error;
  for(let j=local.length-1;j>=0;j--){
    for(let i=old.length-1;i>=0;i--){
      if(!eq(old[i],local[j]))continue;
      let k=0;while(k<=i&&k<=j&&eq(old[i-k],local[j-k]))k++;
      if(k>1||j===0||i===0)return [...old.slice(0,i+1-k),...local.slice(i+1===k?0:j+1-k,j+1),...old.slice(i+1),...local.slice(j+1)];
    }
  }
  return [...old,...local];
}
function renderMedia(m){
  return (m.media||[]).map(({url,name})=>{
    if(/^data:image\/(png|jpeg|webp|gif);base64,/i.test(url))return `<img class="chat-media" src="${esc(url)}" alt="${esc(name||'Muse 图片')}">`;
    if(/^data:video\/(mp4|webm);base64,/i.test(url))return `<video class="chat-media" controls src="${esc(url)}"></video>`;
    if(/^data:audio\/(mpeg|mp3|wav|ogg);base64,/i.test(url))return `<audio class="chat-media" controls src="${esc(url)}"></audio>`;
    return `<small>${esc(name||'附件')} · 请在官网查看</small>`;
  }).join('');
}
$('exportChat').onclick=()=>{
  const t=records[thread],rows=messages(t);if(!rows.length)return;
  const body=rows.map(m=>`## ${m.role==='user'?'我':'Muse'}\n\n${m.content||''}${m.error?'\n\n错误 · '+m.error:''}`).join('\n\n');
  const link=document.createElement('a');link.href=URL.createObjectURL(new Blob(['# '+t.title+'\n\n'+body],{type:'text/markdown;charset=utf-8'}));
  link.download='Muse-'+selected+'-'+thread+'.md';link.click();setTimeout(()=>URL.revokeObjectURL(link.href),3000);
};
const lastKey=id=>'muse.last.'+id;
function drawThreads(){
  const q=$('searchChat').value.trim().toLowerCase();
  const list=Object.entries(records).sort((a,b)=>b[1].updated-a[1].updated);
  $('sessions').innerHTML=list.map(([id,t])=>{
    const title=t.title||'官网会话', all=messages(t);
    const hit=q&&all.find(m=>m.content.toLowerCase().includes(q));
    if(q&&!title.toLowerCase().includes(q)&&!hit)return '';
    return `<button data-thread="${esc(id)}" class="${thread===id&&!taskView?'chosen':''}"><b>${esc(title)}</b><small>${esc(hit?.content||all.at(-1)?.content||'点击加载官网记录')}</small><small>${t.path?'官网 · ':''}${t.updated?stamp(t.updated):'历史会话'}</small></button>`;
  }).join('')||(q?'<small>没有匹配的话题</small>':'<small>新对话会自动保存在这里</small>');
  if(jobs.length)$('sessions').insertAdjacentHTML('afterbegin',`<button data-jobs="1">任务记录 · ${jobs.length}</button>`);
}
function drawMessages(rows){
  if(!rows.length){
    const a=current();
    if(a?.ok===false)empty('登录已失效','重新登录后就能同步官网记录，已有对话仍保存在本机。','<button data-click="relogin" class="accent">重新登录</button>');
    else empty('开始与 Muse 对话','输入消息与 Muse 对话；需要新建会话时会自动保存之前的记录。');return;
  }
  $('view').innerHTML=rows.map((m,i)=>`<div class="bubble ${m.role==='user'?'mine':''}${m.error?' error':''}"><small>${m.role==='user'?'我':'Muse'} ${m.at?stamp(m.at):''} <button data-msg="${i}">复制</button></small><div>${esc(m.content)}</div>${renderMedia(m)}${m.error?`<div class="error-text">${esc(m.error)}</div>${rows[i-1]?.role==='user'?`<button data-retry="${i-1}">重新编辑</button>`:''}`:m.pending?'<small>等待回复中…</small>':''}</div>`).join('');
  $('view').scrollTop=$('view').scrollHeight;
}
function drawJobs(items=jobs){
  const q=$('searchChat').value.trim().toLowerCase();
  const cards=items.filter(t=>items!==jobs||[t.prompt,t.id].join(' ').toLowerCase().includes(q)).map(t=>`<div class="card"><strong>${t.kind==='video'?'视频':'图片'} · ${esc(({completed:'已完成',queued:'排队中',processing:'生成中',failed:'失败'})[t.status]||t.status)}</strong> ${esc(t.progress??'')}<small>${stamp(t.created_at)} · ${esc(accounts.find(a=>a.id===t.account)?.label||'等待分配')} · ${esc(t.id)}</small><p>${esc(t.prompt)}</p>${esc(t.error)}${t.kind==='video'&&t.status==='completed'?`<button data-video="${esc(t.id)}">预览 / 下载</button>`:''}</div>`).join('');
  if(items!==jobs){$('view').insertAdjacentHTML('beforeend',cards);return}
  $('view').innerHTML=cards;
  if(!$('view').children.length)empty('暂无匹配的任务','这个账号提交的图片和视频任务会显示在这里。');
}
async function conversations(a,n){
  const id=a.id;
  if(providerOf(a)!=='muse'){
    owner=id;thread='';records={};jobs=[];$('threadBar').hidden=true;
    empty(providerName(a)+' 独立账号',providerName(a)+' 的官网会话与对话请在「浏览器」标签中直接操作。该账号仍拥有独立 Cookie、代理与保存目录。','<button data-tab="browser" class="accent">打开独立浏览器</button>');
    return;
  }
  if(owner!==id){
    const old=await host.storage.get('muse.chat.'+id);
    if(Array.isArray(old)&&old.length)await api(route(id)+'/legacy',old);
    const saved=await host.storage.get(lastKey(id));if(n!==epoch)return;
    owner=id;thread=saved??null;taskView=false;$('searchChat').value='';$('syncState').textContent='';
  }
  const result=await api(route(id)+'/threads');if(n!==epoch)return;
  records=result.threads;jobs=result.tasks;
  if(thread===null||thread&&!records[thread])thread=Object.keys(records).sort((a,b)=>records[b].updated-records[a].updated)[0]??null;
  const t=records[thread];$('threadBar').hidden=false;
  $('topic').textContent=taskView?'全部任务':t?.title||'新对话';
  $('topic').title=$('topic').textContent;
  $('exportChat').hidden=taskView||!messages(t).length;
  $('hint').textContent=(t?.path?.startsWith('/thread/')||!result.native?'网页会话':'原生会话')+' · Enter 发送';
  $('official').hidden=taskView||!t?.path;
  $('sync').disabled=$('official').disabled=busy;
  $('makeFilm').disabled=busy||!a.available;
  $('jobs').textContent=taskView?'返回会话':'任务记录';
  $('composer').hidden=!a.available||taskView||!['chat','film'].includes(tab)||((tab==='film'||filming)&&!videoReady(a));
  drawThreads();
  if(taskView){drawJobs();if(jobs.some(t=>['queued','processing'].includes(t.status)))timer=setTimeout(guard(render),4000);return}
  const rows=messages(t);
  drawMessages(rows);
  if(a.ok!==false&&!waiting(a)&&t?.path&&!t.snapshot)autoSnapshot(id,thread);
  const linked=jobs.filter(j=>thread&&j.muse_thread_id===thread);
  if(linked.length)drawJobs(linked);
  if((t?.rows.at(-1)?.pending&&Date.now()/1000-t.rows.at(-1).at<650)||linked.some(t=>['queued','processing'].includes(t.status)))timer=setTimeout(guard(render),3000);
  if(a.available)autoOfficial(id);else $('syncState').textContent=a.ok===false?'登录失效 · 显示本地记录':'已暂停同步';
}
async function choose(id){
  if(busy||owner!==selected)return;
  filming=false;taskView=false;thread=id;$('text').value='';document.body.classList.remove('browse');
  await host.storage.set(lastKey(selected),id);
  if(id)snapTried.delete(selected+':'+id);
  if($('historyDlg')?.open)$('historyDlg').close();
  await render();
}
async function sync(id){
  const aid=selected;
  $('syncState').textContent=id?'正在读取话题…':'正在同步官网话题…';
  await run(async()=>{
    const result=await api(route(aid)+'/history',{id}).catch(e=>{$('syncState').textContent=e.message;throw e});
    $('syncState').textContent=id?'已更新当前话题':`官网 · ${result.count} 个话题`; 
    notify(id?`已读取官网当前会话的 ${result.count} 条消息`:`已从官网读取 ${result.count} 个历史会话`);
  });
}
$('sync').onclick=guard(()=>sync(''));$('official').onclick=guard(()=>sync(thread));
$('searchChat').oninput=()=>{drawThreads();if(taskView)drawJobs()};
$('jobs').onclick=guard(()=>{if(!busy){filming=false;taskView=!taskView;return render()}});
$('makeFilm').onclick=guard(()=>{
  if(busy)return;
  if(!thread||taskView)return change('film');
  filming=!filming;return render();
});
async function sendChat(a,text){
  const info=$('sendStatus'),started=Date.now();let status='正在发送…';
  const progress=()=>{info.textContent=status+' · '+Math.floor((Date.now()-started)/1000)+' 秒'};
  info.hidden=false;progress();const clock=setInterval(progress,1000);
  try{
  const response=await fetch(server.baseUrl+route(a.id)+'/talk',{method:'POST',headers:{Authorization:'Bearer '+server.apiKey,'Content-Type':'application/json'},body:JSON.stringify({id:thread,text})});
  if(!response.ok){let m='发送失败 HTTP '+response.status;try{const v=await response.json();m=typeof v.detail==='string'?v.detail:v.error?.message||v.error||m}catch{}throw Error(m)}
  const reader=response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buf='',done=false,target;
  while(true){
    const part=await reader.read();if(part.done)break;
    const lines=(buf+part.value).split('\n');buf=lines.pop();
    for(const line of lines){
      if(!line.trim())continue;
      const item=JSON.parse(line);
      if(item.id){
        const rows=messages(records[thread]);thread=item.id;
        drawMessages([...rows,{role:'user',content:text},{role:'assistant',content:''}]);
        target=$('view').lastElementChild.querySelector('div');
        status='已提交，等待 Muse 连接';progress();
        if($('text').value.trim()===text)$('text').value='';
        await host.storage.set(lastKey(a.id),thread);
      }
      if(item.status){status=item.status;progress()}
      if(item.delta||typeof item.content==='string'){
        const follow=$('view').scrollHeight-$('view').clientHeight-$('view').scrollTop<65;
        if(item.delta)target.append(item.delta);else target.textContent=item.content;
        status='Muse 正在回复';progress();if(follow)$('view').scrollTop=$('view').scrollHeight;
      }
      if(item.error)throw Error(item.error);if(item.done)done=true;
    }
  }
  if(!done)throw Error('连接中断，请刷新记录确认，未自动重发');
  }finally{clearInterval(clock);info.hidden=true}
}
async function render(){
  if(busy)return;
  document.querySelector('#actions .iso-tools')?.remove();
  $('notice').hidden=true;
  const n=++epoch,a=current();clearTimeout(timer);syncLayout();drawList();$('threadBar').hidden=true;
  clearTimeout(roomTimer);$('mentions').hidden=$('stopGroup').hidden=true;
  $('network').hidden=false;$('groupBar').hidden=true;$('composer').classList.remove('group-composer');
  if(browserAid&&browserAid!==selected){stopBrowser();browserAid='';if(isoState.open||isoState.key||loginIso)closeIsoActive(true);}
  document.querySelectorAll('nav button,#modes button').forEach(b=>b.classList.toggle('active',b.dataset.tab===tab));
  $('title').textContent=a?.label||'账号工作台'; $('subtitle').textContent=a?`${providerName(a)} · ${state(a)} · ${a.proxy?'独立代理':'默认网络'}`:'账号与会话管理';
  $('account').hidden=!a;$('modes').hidden=!a||providerOf(a)!=='muse';
  $('view').classList.toggle('web-mode',tab==='browser');$('view').classList.remove('iso-mode');
  $('activate').hidden=!a||a.enabled||waiting(a);$('quota').hidden=!a||providerOf(a)!=='muse';
  $('quota').disabled=busy||!canCheck(a);
  $('quota').textContent=a?.review_due?'复核额度':'查额度';$('network').disabled=busy||!!(a&&waiting(a));$('activate').disabled=busy;
  $('makeFilm').hidden=!a||providerOf(a)!=='muse';
  $('composer').hidden=!a||!['chat','film'].includes(tab)||((tab==='film'||filming)&&!videoReady(a))||providerOf(a)!=='muse';
  $('send').disabled=busy;$('reset').disabled=busy;
  $('reset').hidden=tab!=='chat';$('makeFilm').textContent=filming?'取消拍片':'发视频任务';$('options').hidden=tab!=='film'&&!filming;$('send').textContent=busy?'处理中…':(tab==='film'||filming)?'发送视频':'发送 ↵';
  $('text').placeholder=(tab==='film'||filming)?'描述画面、运镜和镜头':'发送消息给 Muse（Enter 发送）';$('view').replaceChildren();
  if(tab!=='browser'){
    stopIsoPoll();
    if(isoEventOff){isoEventOff();isoEventOff=null}
    if(isoState.open&&isoState.key&&isolatedReady())host.isolatedWeb.hide(isoState.key).catch(()=>{});
  }
  drawUsageHeader();
  if(tab==='spark')return brain(a,n);
  if(tab==='group')return renderGroup(n);
  if(tab==='browser')return browserView(a,n);
  if(!a){empty('还没有账号','点击网页登录，在隔离网页里完成登录后会自动保存账号并打开该账号的独立网页。','<button data-click="quickLogin" class="accent">＋ 网页登录</button>');return}
  const info=providerOf(a)!=='muse'?(a.enabled?'独立浏览器环境已就绪，可在「浏览器」标签打开并操作该账号。':'当前账号未启用；可在账号设置里启用，然后在「浏览器」标签打开。'):waiting(a)?'暂停至 '+stamp(a.hold_until||a.video_cooldown_until)+'，到期后手动复核额度。':a.ok===false?'登录态可能已失效。可在账号设置里导入新 Cookie 或重新登录账号。':a.review_due?'请启用账号后复核额度。':a.available?'当前会话可用。':'当前账号未启用；启用后即可参与调度。';
  if(tab==='pulse'){
    const quota=providerOf(a)==='muse'?`<small>${usedLabel(a)} · ${esc(resetLabel(a.quota))} · 额外额度 ${esc(a.quota?.extra_left||'未知')}</small>`:'';
    $('view').innerHTML=`<div class="card"><strong>${state(a)}</strong><p>${esc(info)}</p><small>服务类型 ${esc(providerName(a))}${siteUrlOf(a)?' · '+esc(siteUrlOf(a)):''}</small><small>上次使用 ${a.last_used?stamp(a.last_used):'暂无'} · ${esc(a.proxy?.server||'默认网络')}</small>${quota}<small>独立环境目录 ${esc(a.profile_dir||'—')}${a.profile_custom?'（自定义）':'（默认根目录）'}</small><button data-click="brain">用 Magpie 分析</button></div>`+(a.diagnostics||[]).slice().reverse().map(e=>`<div class="card"><small>${stamp(e.at)} · ${esc(e.action)} ${e.status?'· HTTP '+esc(e.status):''}</small>${esc(e.message)}</div>`).join('');return;
  }
  if(tab==='film'){if(providerOf(a)!=='muse'){empty(providerName(a)+' 独立账号',providerName(a)+' 暂不支持 Muse 视频任务，请在「浏览器」标签直接操作官网。','<button data-tab="browser" class="accent">打开独立浏览器</button>');return}return videos(a,n,info)}
  await conversations(a,n);if(n!==epoch)return;
  if(providerOf(a)==='muse'&&!a.available&&!(a.ok===false&&!taskView&&!messages(records[thread]).length)){const banner=document.createElement('div');banner.className='card';banner.append(document.createTextNode(info));const c=document.createElement('button');c.dataset.click='account';c.textContent='账号设置 / 导入 Cookie';banner.append(c);const b=document.createElement('button');b.className='accent';b.dataset.click='relogin';b.textContent='网页登录账号';banner.append(b);$('view').prepend(banner)}
}
let autoOpenBrowser=false;
function change(next,id=selected){
  if(busy)return notify('请等当前操作结束');
  if(id!==selected||next!==tab){switchDraft(next,id,groupId);$('player').close()}
  autoOpenBrowser=next==='browser'&&(!isoState.open||isoState.aid!==id);
  filming=false;selected=id;tab=next;document.body.classList.remove('browse');return render();
}
async function run(fn){if(busy)return;clearTimeout(timer);busy=true;$('send').disabled=true;$('reset').disabled=true;$('send').textContent='处理中…';try{await fn()}finally{busy=false;await load()}}
let loginProxy=null, loginRun=0, reloginId='', frameTimer=null, frameBusy=false, frameUrl='', loginFrame={width:1120,height:760};
function stopFrames(){
  clearTimeout(frameTimer);frameTimer=null;frameBusy=false;
  if(frameUrl){URL.revokeObjectURL(frameUrl);frameUrl='';}
  const img=$('loginShot');if(img)img.removeAttribute('src');
  if($('loginWait'))$('loginWait').hidden=false;
}
function lockLogin(locked){
  for(const id of ['start','label'])$(id).disabled=locked;
  for(const el of $('proxyForm').elements)el.disabled=locked;
  if($('loginProvider'))$('loginProvider').disabled=locked||!!reloginId;
  if($('loginSiteUrl'))$('loginSiteUrl').disabled=locked||!!reloginId;
  if($('loginImport'))$('loginImport').disabled=locked;
  $('cancel').disabled=false;
}
function login(id=''){
  if(busy||$('login').open)return;
  reloginId=typeof id==='string'?id:'';
  const a=reloginId?accounts.find(x=>x.id===reloginId):null;
  $('login').classList.remove('running');
  $('login').classList.toggle('relogin',Boolean(reloginId));
  $('loginTitle').textContent=reloginId?'重新登录账号':'新增账号';
  $('start').textContent='开始登录';$('webLogin').hidden=true;$('progress').textContent='';if($('loginImport'))$('loginImport').textContent=reloginId?'导入 Cookie 更新':'改用 Cookie 导入';
  fillProviders($('loginProvider'),a?providerOf(a):'muse');
  $('loginSiteUrl').value=a&&providerOf(a)==='custom'?(a.site_url||''):'';
  syncSiteRow($('loginProvider'),$('loginSiteRow'),$('loginSiteUrl'),Boolean(reloginId));
  $('login').querySelector('.error')?.remove();stopFrames();stopIsolatedLogin();loginProxy=null;
  if(reloginId){
    $('label').value=a?.label||reloginId;
    $('loginRoute').textContent=a?.proxy?.server||'默认网络';
    $('loginTip').textContent='点击开始登录后会打开独立 Chrome 登录窗口，在窗口中重新登录即可恢复当前账号，其他账号不受影响。';
  }else{
    $('label').value='';$('loginRoute').textContent='';
    $('loginTip').textContent='点击开始登录后会打开独立 Chrome 登录窗口，在窗口中完成登录；确认登录态后自动保存，取消或超时仍可重试。';
    openNetwork();$('inlineNetwork').append($('proxyForm'));
  }
  if(isolatedReady())$('loginTip').textContent=reloginId?'点击开始登录后会在窗口内打开独立的隔离网页，直接在里面登录即可自动保存并恢复当前账号，其他账号不受影响。':'点击开始登录后会在窗口内打开独立的隔离网页，直接在里面完成登录即可自动保存为新账号。';
  lockLogin(false);$('login').showModal();
}
function reloginAccount(){const a=current();if(a)return login(a.id)}
function viewPoint(e){
  const img=$('loginShot'),r=img.getBoundingClientRect();if(!r.width||!r.height)return null;
  return {x:Math.round(Math.max(0,Math.min(1,(e.clientX-r.left)/r.width))*loginFrame.width),
          y:Math.round(Math.max(0,Math.min(1,(e.clientY-r.top)/r.height))*loginFrame.height)};
}
function stopIsolatedLogin(){
  const ctx=loginIso;loginIso=null;
  if(!ctx)return;
  if(ctx.timer)clearInterval(ctx.timer);
  if(ctx.key&&isolatedReady())host.isolatedWeb.close(ctx.key).catch(()=>{});
  const saveBtn=$('webSave');if(saveBtn){saveBtn.hidden=true;saveBtn.disabled=false;}
  const typeBar=$('loginTypeBar');if(typeBar)typeBar.hidden=false;
  const legacyHint=$('loginLegacyHint');if(legacyHint)legacyHint.hidden=false;
  const wait=$('loginWait');if(wait)wait.hidden=false;
}
async function saveIsolatedLogin(auto=false){
  const ctx=loginIso;if(!ctx)return;
  const saveBtn=$('webSave');if(saveBtn)saveBtn.disabled=true;
  try{
    const web=isoCookiesFromList(((await host.isolatedWeb.cookies.get(ctx.key,[ctx.site]))||{}).cookies);
    const names=Object.keys(web.cookies);
    if(!names.length)throw Error('网页里还没有可保存的登录 Cookie，请先完成登录');
    if(providerOf({provider:ctx.provider})==='muse'&&!web.cookies.hatch_sess)throw Error('还没有检测到 Muse 登录会话（hatch_sess），请先在网页里完成登录');
    let id=ctx.relogin;
    if(id){
      const pool=await isoExportAccount(id).catch(()=>({cookies:{},expires:{}}));
      await api(route(id)+'/cookies',{cookies:{...pool.cookies,...web.cookies},expires:{...pool.expires,...web.expires}});
    }else{
      const label=$('label').value.trim()||providerName({provider:ctx.provider})+' 账号 '+(accounts.length+1);
      const res=await api('/admin/accounts',{label,cookies:web.cookies,expires:web.expires,enabled:true,proxy:loginProxy,provider:ctx.provider,site_url:ctx.site});
      id=res&&res.added&&res.added[0]?res.added[0].id:'';
    }
    if(ctx.timer)clearInterval(ctx.timer);ctx.timer=null;
    loginIso=null;
    if(ctx.key&&isolatedReady())host.isolatedWeb.close(ctx.key).catch(()=>{});
    officialTried.delete(id);switchDraft('browser',id,groupId);tab='browser';autoOpenBrowser=true;document.body.classList.remove('browse');
    $('login').close();
    await load(id);
    if(providerOf({provider:ctx.provider})==='muse'&&id)verifyAccounts([id]).catch(e=>notify(e.message));
    notify((auto?'已自动保存登录账号':'已保存登录账号')+(ctx.provider==='muse'?'，正在校验会话与额度。':'。'));
  }catch(e){
    if(saveBtn)saveBtn.disabled=false;
    if(auto){const st=$('webStatus');if(st)st.textContent=e.message}else notify(e.message);
  }
}
async function startIsolatedLogin(){
  loginProxy=reloginId?null:proxyFields();
  const provider=$('loginProvider').value||'muse';
  const relogin=reloginId;
  const site=siteUrlFor($('loginProvider'),$('loginSiteUrl'));
  const key=relogin?'relogin-'+String(relogin).replace(/[^A-Za-z0-9._-]/g,'').slice(0,40):'login-'+provider.replace(/[^A-Za-z0-9._-]/g,'').slice(0,20)+'-'+Date.now();
  stopIsolatedLogin();
  const run=++loginRun;
  lockLogin(true);
  $('login').classList.add('running');
  $('webLogin').hidden=false;
  $('webStatus').textContent='正在窗口内打开官方登录页…';
  $('loginWindowTip').textContent='已在窗口内打开隔离网页：直接在下方的页面里操作（输入账号、验证码、完成人机验证等），检测到登录态会自动保存。';
  const saveBtn=$('webSave');if(saveBtn){saveBtn.hidden=true;saveBtn.disabled=true;}
  const typeBar=$('loginTypeBar');if(typeBar)typeBar.hidden=true;
  const legacyHint=$('loginLegacyHint');if(legacyHint)legacyHint.hidden=true;
  const wait=$('loginWait');if(wait)wait.hidden=false;
  loginIso={key,run,site,provider,relogin,timer:null};
  try{
    // 弹窗刚显示时（尤其内嵌 iframe）布局可能尚未完成，重试取一次可交互区域
    let rect=$('loginViewport').getBoundingClientRect(),bounds=isoElementRect($('loginViewport'));
    for(let i=0;i<25&&!bounds;i++){await new Promise(r=>setTimeout(r,40));rect=$('loginViewport').getBoundingClientRect();bounds=isoElementRect($('loginViewport'))}
    if(!bounds)throw Error('登录页面区域尚未就绪（'+Math.round(rect.width)+'×'+Math.round(rect.height)+'），请稍后重试');
    await host.isolatedWeb.open({key,url:site,title:'登录 · '+providerName({provider}),bounds});
    if(wait)wait.hidden=true;
    const timer=setInterval(async()=>{
      if(!loginIso||loginIso.key!==key||loginIso.run!==run||run!==loginRun)return;
      try{
        const web=isoCookiesFromList(((await host.isolatedWeb.cookies.get(key,[site]))||{}).cookies);
        if(!Object.keys(web.cookies).length)return;
        if(saveBtn){saveBtn.hidden=false;saveBtn.disabled=false;}
        if(provider==='muse'&&web.cookies.hatch_sess){
          clearInterval(timer);
          if(loginIso)loginIso.timer=null;
          $('webStatus').textContent='已检测到登录会话，正在保存…';
          await saveIsolatedLogin(true);
        }else if(provider==='muse'){
          $('webStatus').textContent='等待完成 Muse 登录（检测到登录会话后自动保存）…';
        }else{
          $('webStatus').textContent='完成登录后点击「我已登录，保存账号」即可。';
        }
      }catch{/* 分区 Cookie 暂时读不到，下一轮重试 */}
    },1500);
    if(loginIso&&loginIso.key===key)loginIso.timer=timer;
  }catch(e){
    stopIsolatedLogin();
    $('login').classList.remove('running');
    $('webLogin').hidden=true;
    lockLogin(false);
    $('progress').textContent=e.message;
    throw e;
  }
}
let loginInputQueue=Promise.resolve();
function loginInput(payload){
  if(!$('login').classList.contains('running'))return loginInputQueue;
  // 串行发送，避免快速输入/连续点击时请求乱序
  loginInputQueue=loginInputQueue.then(()=>api('/admin/login/input',payload)).catch(e=>{$('webStatus').textContent=e.message});
  return loginInputQueue;
}
function frameLoop(run){
  clearTimeout(frameTimer);
  if(run!==loginRun||frameBusy||!$('login').open||$('webLogin').hidden)return;
  frameBusy=true;
  (async()=>{
    try{
      const r=await fetch(server.baseUrl+'/admin/login/frame',{headers:{Authorization:'Bearer '+server.apiKey},cache:'no-store'});
      if(r.ok&&run===loginRun){
        const blob=await r.blob(),url=URL.createObjectURL(blob),img=$('loginShot');
        await new Promise(done=>{img.onload=()=>{if(frameUrl)URL.revokeObjectURL(frameUrl);frameUrl=url;done()};img.onerror=()=>{URL.revokeObjectURL(url);done()};img.src=url});
        if(run===loginRun)$('loginWait').hidden=true;
      }
    }catch(e){}
    frameBusy=false;
    if(run===loginRun&&!$('webLogin').hidden&&$('login').open)frameTimer=setTimeout(()=>frameLoop(run),320);
  })();
}
$('loginViewport').addEventListener('click',e=>{
  const p=viewPoint(e);if(!p)return;
  $('loginViewport').focus({preventScroll:true});loginInput({type:'click',...p});
});
$('loginViewport').addEventListener('wheel',e=>{
  const p=viewPoint(e);if(!p)return;e.preventDefault();loginInput({type:'wheel',...p,deltaY:Math.round(e.deltaY)});
},{passive:false});
$('loginViewport').addEventListener('keydown',e=>{
  if((e.ctrlKey||e.metaKey)&&!e.altKey&&e.key.toLowerCase()==='v'){
    e.preventDefault();
    (async()=>{try{const t=await host.clipboard.readText();if(t)loginInput({type:'text',text:t.slice(0,2000)})}catch(err){$('webStatus').textContent=err.message}})();
    return;
  }
  if(e.ctrlKey||e.metaKey||e.altKey)return;
  const special=['Enter','Tab','Backspace','Escape','Delete','ArrowLeft','ArrowRight','ArrowUp','ArrowDown'];
  if(special.includes(e.key)){e.preventDefault();loginInput({type:'key',key:e.key});}
  else if(e.key.length===1){e.preventDefault();loginInput({type:'text',text:e.key});}
});
$('loginSend').onclick=()=>{const text=$('loginType').value;if(!text)return;$('loginType').value='';loginInput({type:'text',text})};
$('loginType').onkeydown=e=>{if(e.key==='Enter'&&!e.isComposing){e.preventDefault();$('loginSend').click()}};
$('webReload').onclick=guard(async()=>{
  if(loginIso&&loginIso.key){await host.isolatedWeb.reload();$('webStatus').textContent='正在刷新登录页…';return}
  try{await api('/admin/login/reload',{});$('webStatus').textContent='正在刷新官方登录页…'}catch(e){$('webStatus').textContent=e.message}
});
if($('webSave'))$('webSave').onclick=guard(()=>saveIsolatedLogin(false));
async function pollLogin(s,run){
  if(run!==loginRun)return;
  $('progress').textContent=s.message||'等待登录…';
  if(s.running){
    loginFrame.width=s.frame_width||1120;loginFrame.height=s.frame_height||760;
    $('login').classList.add('running');$('webLogin').hidden=false;
    $('webStatus').textContent=s.message||'请在官方页面完成登录';
    loginTimer=setTimeout(guard(async()=>{
      try{await pollLogin(await api('/admin/login/status'),run)}catch(e){if(run===loginRun)lockLogin(false);throw e}
    }),500);
    if(!frameTimer&&!frameBusy)frameLoop(run);
    return;
  }
  clearTimeout(loginTimer);stopFrames();$('webLogin').hidden=true;$('login').classList.remove('running');lockLogin(false);
  if(s.state==='success'){
    const id=s.account?.id||reloginId;
    officialTried.delete(id);$('login').close();tab='browser';autoOpenBrowser=true;$('text').value='';document.body.classList.remove('browse');
    await load(id);
    if(providerOf(accounts.find(x=>x.id===id)||{})==='muse')api('/admin/accounts/'+encodeURIComponent(id)+'/quota',{}).then(()=>load(id)).catch(()=>{});
    notify(s.message||'登录完成');return;
  }
  if(s.message||s.error)$('progress').textContent=s.message||s.error;
}
$('start').onclick=guard(async()=>{
  if(isolatedReady()){
    try{await startIsolatedLogin()}catch(e){$('progress').textContent=e.message}
    return;
  }
  loginProxy=reloginId?null:proxyFields();
  const run=++loginRun;lockLogin(true);$('login').querySelector('.error')?.remove();
  $('webStatus').textContent='正在打开官方登录窗口…';
  const provider=$('loginProvider').value||'muse';
  const payload={label:$('label').value.trim(),proxy:loginProxy};
  if(reloginId)payload.relogin_id=reloginId;
  else{payload.provider=provider;payload.site_url=siteUrlFor($('loginProvider'),$('loginSiteUrl'))}
  try{await pollLogin(await api('/admin/login/start',payload),run)}
  catch(e){if(run===loginRun)lockLogin(false);throw e}
});
$('loginImport').onclick=()=>{const target=reloginId;$('login').close();openCookieImport(target)};
$('cancel').onclick=guard(async()=>{
  loginRun++;clearTimeout(loginTimer);stopFrames();
  if(loginIso){stopIsolatedLogin();$('login').close();await load();return}
  if($('start').disabled)await api('/admin/login/cancel',{});
  $('login').close();await load();
});
$('login').onclose=()=>{
  loginRun++;clearTimeout(loginTimer);stopFrames();stopIsolatedLogin();probeId++;
  $('login').classList.remove('running','relogin');$('webLogin').hidden=true;lockLogin(false);
  $('proxyForm').reset();$('proxy').append($('proxyForm'));loginProxy=null;reloginId='';$('label').value='';
  $('loginProvider').disabled=false;$('loginProvider').value='muse';$('loginSiteUrl').value='';$('loginSiteUrl').disabled=false;
  syncSiteRow($('loginProvider'),$('loginSiteRow'),$('loginSiteUrl'));
};
$('loginProvider').onchange=()=>syncSiteRow($('loginProvider'),$('loginSiteRow'),$('loginSiteUrl'));
$('login').oncancel=e=>{e.preventDefault();$('cancel').click()};$('add').onclick=()=>login();
$('activate').onclick=guard(()=>run(()=>api(route(selected),{enabled:true},'PATCH')));
$('manage').onclick=openAdmin;
if($('openSettings'))$('openSettings').onclick=openSettings;
if($('closeSettings'))$('closeSettings').onclick=()=>$('settingsDlg').close();
if($('closeAdmin'))$('closeAdmin').onclick=()=>$('adminDlg').close();
for(const id of ['settingsDlg','adminDlg']){const d=$(id);if(d)d.onclick=e=>{if(e.target===d)d.close()};}
window.addEventListener('message',e=>{
  if(e.source===$('adminFrame').contentWindow&&e.data?.source==='muse-studio'&&e.data.kind==='close-admin')$('adminDlg').close();
});
$('adminDlg').onclose=()=>{$('adminFrame').removeAttribute('src');if(server&&!busy)load().catch(e=>notify(e.message))};
$('reset').onclick=$('newChat').onclick=guard(()=>choose(''));
if($('history'))$('history').onclick=()=>{drawThreads();$('historyDlg').showModal()};
if($('closeHistory'))$('closeHistory').onclick=()=>$('historyDlg').close();
$('historyDlg').onclick=e=>{if(e.target===$('historyDlg'))$('historyDlg').close()};
$('text').onkeydown=e=>{if(!e.isComposing&&handleMentionKey(e))return;if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();$('composer').requestSubmit()}};
$('composer').onsubmit=guard(async e=>{
  e.preventDefault();const a=current(),prompt=$('text').value.trim();if(!prompt||busy||(tab!=='group'&&!a))return;
  if(tab==='group'){await sendGroup(prompt);return}
  if((tab==='film'||filming)&&!videoReady(a))return notify('账号当前不可用，无法提交视频任务');
  await run(async()=>{
    if(tab==='film'||filming)await submitVideo(a,prompt);
    else await sendChat(a,prompt);
    if($('text').value.trim()===prompt)$('text').value='';
  });
});
document.onclick=guard(async e=>{
  const b=e.target.closest('button');if(!b)return;
  if(b.dataset.edit){if(busy)return notify('请等待当前操作完成');if(selected!==b.dataset.edit)await change(tab,b.dataset.edit);openAccount();return}
  if(b.dataset.delete)return busy?notify('请等待当前操作完成'):deleteAccountById(b.dataset.delete);
  if(b.dataset.service)return manageService(b.dataset.service);
  if(b.dataset.dir)return pickDir(b.dataset.dir,'选择保存目录');
  if(b.dataset.click==='settings')return openSettings();
  if(b.dataset.click==='newGroup')return createGroup();
  if(b.dataset.thread)return choose(b.dataset.thread);
  if(b.dataset.jobs&&!busy){filming=false;taskView=true;document.body.classList.remove('browse');return render()}
  if(b.dataset.retry!==undefined&&!b.dataset.retry.startsWith('task_')){$('text').value=messages(records[thread])[Number(b.dataset.retry)]?.content||'';$('text').focus();return}
  if(b.dataset.msg!==undefined)return host.clipboard.writeText(b.parentElement.nextElementSibling.textContent);
  if(b.dataset.tab){
    if(tab===b.dataset.tab){if(narrow())setBrowse(false);return}
    return change(b.dataset.tab);
  }
  if(b.dataset.id){
    const next=tab==='chat'&&providerOf(accounts.find(a=>a.id===b.dataset.id))==='muse'?'chat':'browser';
    if(next===tab&&b.dataset.id===selected){if(narrow())setBrowse(false);return}
    return change(next,b.dataset.id)
  }
  if(b.dataset.click==='relogin')return reloginAccount();if(b.dataset.click==='quickLogin')return quickLogin();if(b.dataset.click==='login')return login();if(b.dataset.click==='brain')return change('spark');if(b.dataset.click==='account')return openAccount();
  if(b.dataset.video)return preview(b.dataset.video);
});
// 旧版「待登录账号」流程已移除：启动时清理遗留的 pending 记录与登录分区，避免盖住账号网页。
async function cleanupPendingLogin(){
  try{ await host.storage.set('pendingLogin',null); }catch{/* 无记录 */}
  if(!isolatedReady())return;
  try{
    const keys=['login-muse-pending'];
    const recent=await host.isolatedWeb.recentKeys?.();
    for(const item of (recent?.keys||[]).slice(0,5)){
      if(item&&/^login-/.test(String(item.key||''))&&!keys.includes(item.key))keys.push(item.key);
    }
    for(const key of keys){
      await host.isolatedWeb.close(key).catch(()=>{});
      await host.isolatedWeb.clearData(key).catch(()=>{});
    }
  }catch{/* 旧客户端无 recentKeys 能力 */}
}
async function boot(){
  if(!host)throw Error('请在若道桌面端打开 Muse 反代');await host.ready;
  let data=await serviceCommand('status').catch(()=>({}));
  if(!data.server?.managed||!data.server?.running){
    // 服务被停掉、或刚安装依赖后没自动重启：先自动拉起一次，别把账号丢成「0 个」。
    await serviceCommand('start').catch(()=>null);
    data=await serviceCommand('status').catch(()=>({}));
  }
  if(!data.server?.managed||!data.server?.running){
    server=null;stopBrowser();closeIsoActive(true);accounts=[];selected='';drawList();
    for(const id of ['threadBar','composer','account','activate','quota'])$(id).hidden=true;
    $('dot').className='warn';$('service').textContent='服务未启动';
    empty('本机服务尚未启动','请先在服务设置里安装并启动本机反代服务，然后再回到工作台。','<button data-click="settings" class="accent">打开服务设置</button>');
    return;
  }
  server=data.server;await restoreWorkbench();await load();
  const active=await api('/admin/login/status');
  if(active.running){
    login(active.relogin_id||'');$('label').value=active.label;
    $('loginRoute').textContent=active.proxy_server||'默认网络';lockLogin(true);
    await pollLogin(active,++loginRun);
  }
  await resumeVideos();
  await cleanupPendingLogin();
  if(tab==='browser'&&selected&&isolatedReady())change('browser',selected);
}
let proxyOwner='', probeId=0, nodes=[];
function drawNodes(list,chosen=''){
  nodes=list;
  $('nodes').replaceChildren(new Option('固定代理池 · 手动填写',''),...list.map(n=>new Option(n.server+(n.username?' · '+n.username:''),n.id)));
  $('nodes').value=chosen;
  $('nodeAction').textContent=$('nodes').value?'移除节点':'存入代理池';
}
$('nodes').onchange=()=>{
  const node=nodes.find(n=>n.id===$('nodes').value);
  $('server').value=node?.server||'';$('user').value=node?.username||'';$('password').value='';
  $('nodeAction').textContent=node?'移除节点':'存入代理池';
  $('secretHint').textContent=node?.has_password?'将使用节点已保存的代理密码。':'';
};
function nodePath(path){return '/admin/proxy/'+path+(proxyOwner?'?aid='+encodeURIComponent(proxyOwner):'')}
$('nodeAction').onclick=guard(async()=>{
  const id=$('nodes').value;
  if(id){
    if(!confirm('从代理池移除该节点？已保存到账号的配置将保留。'))return;
    drawNodes(await api('/admin/proxy/nodes/'+encodeURIComponent(id),null,'DELETE'));
    $('nodes').onchange();$('proxyForm').oninput();return;
  }
  const proxy=proxyFields();if(!proxy)throw Error('请先填写代理入口和认证信息');
  drawNodes(await api(nodePath('nodes'),{proxy}));$('secretHint').textContent='已存入本机代理池，其他账号可手动选用。';
});
function openNetwork(account){
  proxyOwner=account?.id||'';
  const config=account?account.proxy:loginProxy;
  probeId++;$('proxy').querySelector('.error')?.remove();$('proxyTitle').textContent=account?'单账号代理 / IP':'登录代理 / IP';
  $('owner').textContent=account?account.label:($('label').value.trim()||'待登录账号');
  drawNodes(nodes,config?.node_id);
  $('server').value=config?.server||'';$('user').value=config?.username||'';$('password').value='';
  $('secretHint').textContent=config?.has_password||config?.password?'地址和用户名不变时，留空保留原密码。':'';
  const status=account?.proxy_status;
  $('exit').textContent=status?.exit_ip?`上次出口 ${status.exit_ip} · ${stamp(status.checked_at)}`:'出口 IP 未检测';
  $('probe').disabled=false;$('saveProxy').textContent=account?'保存到此账号':'用于本次登录';if(account)$('proxy').showModal();
}
$('network').onclick=()=>{if(!current())return login();openNetwork(current())};

$('closeProxy').onclick=()=>$('proxy').close();
$('proxy').onclose=()=>{probeId++;$('proxyForm').reset()};
$('proxyForm').oninput=e=>{
  if(e&&e.target!==$('nodes')){$('nodes').value='';$('nodeAction').textContent='存入代理池'}
  probeId++;$('probe').disabled=false;$('exit').textContent='出口 IP 未检测';$('proxy').querySelector('.error')?.remove()};
function proxyFields(){
  const server=$('server').value.trim(),username=$('user').value.trim();
  if(!server){if(username||$('password').value)throw Error('请先填写代理入口地址');return null}
  if(!/^(https?|socks5h?):\/\//i.test(server))throw Error('请填写带协议的地址，例如 http://127.0.0.1:7890');
  if(server.includes('@')||/[?#]/.test(server))throw Error('请将代理用户名与密码分别填在下方，地址只填协议、主机和端口');
  const retained=!proxyOwner&&loginProxy?.server===server&&loginProxy.username===username?loginProxy.password:undefined;
  return {server,username,node_id:$('nodes').value||undefined,password:$('password').value||retained};
}
$('probe').onclick=guard(async()=>{
  const proxy=proxyFields();if(!proxy)throw Error('请先填写代理入口地址');
  const n=++probeId;$('probe').disabled=true;$('exit').textContent='正在检测出口…';
  try{
    const result=await api(nodePath('exit'),{proxy});
    if(n===probeId)$('exit').textContent=`出口 ${result.exit_ip} · ${result.latency_ms} ms`;
  }catch(e){if(n===probeId)$('exit').textContent=e.message}
  finally{if(n===probeId)$('probe').disabled=false}
});
$('proxyForm').onsubmit=guard(async e=>{
  e.preventDefault();if(!proxyOwner)return;const proxy=proxyFields();
  await api(route(proxyOwner),{proxy},'PATCH');$('proxy').close();await load();notify('已保存此账号的网络设置');
});
$('endpoint').onclick=guard(async()=>{
  if(!server)return openSettings();
  $('base').value=server.baseUrl+'/v1';$('accountId').value=selected;$('accountId').placeholder='尚未选择账号';
  $('apiPool').textContent=$('routing').textContent;$('copyStatus').textContent='';$('apiModels').textContent='正在读取模型…';$('apiInfo').showModal();
  $('apiPaths').textContent='对话  /chat/completions · /responses · /messages\n图片  /images/generations · /images/edits · /images/tasks\n视频  /videos · /videos/{id}/content';
  const [models,channels]=await Promise.all([api('/v1/models'),api('/admin/upstreams')]);
  $('apiModels').textContent=models.data.map(m=>m.id).join(' · ');
  $('upstreams').replaceChildren(...channels.map(name=>{
    const input=document.createElement('input');input.readOnly=true;input.setAttribute('aria-label',name+' Base URL');
    input.value=server.baseUrl+'/upstreams/'+name+'/v1';input.onclick=()=>input.select();return input;
  }));
  if(!channels.length)$('upstreams').textContent='尚未配置外部 API';
});
$('closeApi').onclick=()=>$('apiInfo').close();
for(const id of ['copyBase','copyKey'])$(id).onclick=guard(async()=>{
  await host.clipboard.writeText(id==='copyKey'?server.apiKey:$('base').value);
  $('copyStatus').textContent=id==='copyKey'?'密钥已复制，请妥善保管':'地址已复制';
});
$('addLocal').onclick=guard(async()=>{
  const btn=$('addLocal');btn.disabled=true;$('copyStatus').textContent='正在添加到本地自定义模型…';
  try{
    const {data=[]}=await api('/v1/models');
    const models=data.map(({id})=>{
      const name=String(id||'');if(!name)return null;
      if(name==='muse-spark')return {id:name,enabled:true,contextWindow:128000,inputTypes:['text'],outputTypes:['text']};
      return {id:name,enabled:true,contextWindow:8000,inputTypes:['text','image'],outputTypes:[/video/i.test(name)?'video':'image']};
    }).filter(Boolean);
    if(!models.length)throw Error('本机服务没有返回可用模型');
    const provider={provider:'muse',name:'Muse 反代',model:models[0].id,baseUrl:server.baseUrl+'/v1',contextWindow:models[0].contextWindow,wireApi:'responses',apiKey:server.apiKey,models,enabled:true,activate:false};
    if(window.codex?.saveCustomModel)await window.codex.saveCustomModel(provider);
    else if(host?.bridge?.invoke)await host.bridge.invoke('saveCustomModel',[provider]);
    else throw Error('当前客户端不支持一键添加到本地');
    $('copyStatus').textContent='已添加到本地自定义模型：'+models.map(m=>m.id).join(' · ');
  }catch(error){$('copyStatus').textContent='添加失败：'+String(error?.message||error);throw error}
  finally{btn.disabled=false}
});
async function brain(a,n){
  $('view').innerHTML='<div class="card"><strong>Magpie 本地</strong><small id="model">正在检查本机接口…</small><p>仅向本机 Magpie 发送最近 5 条诊断摘要，不含账号、密码、对话或代理地址。模型可能通过云端运行。分析只提供建议，不会改动账号。</p><button id="analyze" class="accent" disabled>分析当前记录</button></div><div class="card" id="analysis" hidden></div>';
  try{
    const {model}=await api('/admin/magpie');if(n!==epoch)return;
    $('model').textContent='已连接 · 127.0.0.1:3425 · '+model;
    const btn=$('analyze');if(!a?.diagnostics?.length){btn.textContent='暂无诊断记录';return}
    btn.disabled=false;btn.onclick=guard(async()=>{
      btn.disabled=true;btn.textContent='正在分析…';
      try{const r=await api(route(a.id)+'/diagnose',{});if(n!==epoch)return;
        $('analysis').hidden=false;$('analysis').innerHTML=`<strong>${esc(r.model)}</strong><p>${esc(r.text)}</p>`;
      }finally{btn.disabled=false;btn.textContent='分析当前记录'}
    });
  }catch(e){if(n===epoch)$('model').textContent=e.message}
}
const usePoolVideo=()=>routingSupported&&tab==='film'&&!filming;
const videoReady=a=>usePoolVideo()?accounts.some(x=>providerOf(x)==='muse'&&x.available&&(autoRoute||x.id===fixedAccount)):a.available;
async function submitVideo(a,prompt){
  const t=await api('/v1/videos',{muse_account_id:usePoolVideo()?undefined:a.id,muse_thread_id:filming?thread:null,prompt,model:'muse-video',duration:Number($('duration').value),aspect_ratio:$('ratio').value});
  notify('视频已提交，进度会在本页更新');
  await host.storage.set('muse.video.'+t.id,{pending:true,account:usePoolVideo()?'pool':a.id});
  scheduleVideos();
}
let watch;
function scheduleVideos(){clearTimeout(watch);watch=setTimeout(guard(resumeVideos),5000)}
async function resumeVideos(){
  const data=await host.storage.get();
  const pending=Object.entries(data||{}).filter(([key,m])=>key.startsWith('muse.video.')&&m?.pending);
  let more=false;
  for(const id of new Set(pending.map(([,m])=>m.account))){
    if(id!=='pool'&&!accounts.some(a=>a.id===id))continue;
    const rows=(await api(id==='pool'?'/admin/videos':route(id)+'/videos')).videos;
    for(const t of rows){
      const key='muse.video.'+t.id;if(!data[key]?.pending)continue;
      if(t.status==='completed'&&t.video_path)await syncVideo(t);
      else if(['queued','processing'].includes(t.status))more=true;
      else await host.storage.set(key,{error:t.error||'没有本地文件'});
    }
  }
  if(more)scheduleVideos();
}
const saving=new Set();
async function syncVideo(t){
  if(!t.video_path||saving.has(t.id))return;
  const key='muse.video.'+t.id;saving.add(t.id);
  try{
    const mark=await host.storage.get(key);if(!mark?.pending)return;
    try{
      const r=await host.content.saveDraft({sourcePlugin:'muse-proxy',sourceRef:'video:'+t.id,contentType:'video',title:t.prompt.slice(0,60),body:'',videoPath:t.video_path,platform:'muse',targetPlatforms:[],hashtags:[]});
      if(r?.ok===false||r?.error)throw Error(r.error||'未写入内容管理');
      await host.storage.set(key,{saved:true});notify('视频已同步至内容管理');
    }catch(e){await host.storage.set(key,{error:e.message});notify('入库失败：'+e.message)}
  }finally{saving.delete(t.id)}
}
async function videos(a,n,info){
  if(usePoolVideo()){
    $('title').textContent='视频任务';
    $('subtitle').textContent=autoRoute?'自动切换 · 全部账号':'固定账号 · '+(accounts.find(x=>x.id===fixedAccount)?.label||'不可用');
  }
  const {videos:items}=await api(usePoolVideo()?'/admin/videos':route(a.id)+'/videos');if(n!==epoch)return;
  if(!items.length){empty('在这里生成视频',videoReady(a)?'输入画面描述，选择画幅和时长。完成后可直接预览或下载。':info);return}
  const names={queued:'排队中',processing:'生成中',failed:'失败',completed:'已完成'};
  const records=await host.storage.get()||{};
  for(const t of items){
    const key='muse.video.'+t.id;
    if(t.status==='completed'&&records[key]?.pending){await syncVideo(t);records[key]=await host.storage.get(key)}
  }
  const cards=items.map(t=>{
    const mark=t.status==='completed'?records['muse.video.'+t.id]:null;
    return `<div class="card"><strong>${esc(names[t.status]||t.status)}</strong><small>${stamp(t.created_at)} · ${esc(accounts.find(a=>a.id===t.account)?.label||'等待分配')} · ${esc(t.id)}</small><p>${esc(t.prompt)}</p>${t.error?`<p>${esc(t.error)}</p>`:''}${t.video_path?`<div class="bar"><button class="accent" data-video="${esc(t.id)}">预览 / 下载</button><button data-copy="${esc(t.id)}">复制取片接口</button></div>`:t.status==='completed'?'<small>本机文件不可用</small>':''}${mark?.saved?'<small>已同步至内容管理</small>':''}${mark?.error?`<small>入库失败：${esc(mark.error)}</small><button data-retry="${esc(t.id)}">重试入库</button>`:''}</div>`;
  });
  if(n!==epoch)return;$('view').innerHTML=cards.join('');
  if(items.some(t=>['queued','processing'].includes(t.status)))timer=setTimeout(guard(async()=>{if(n===epoch)await videos(a,n,info)}),3000);
  else if(items[0].status==='failed'){
    const data=await api('/admin/accounts');if(n!==epoch)return;accounts=data.accounts;drawList();
    if(!videoReady(a)){$('composer').hidden=true;$('subtitle').textContent=current()?state(current()):'账号不存在';$('quota').disabled=true;$('network').disabled=true}
  }
}
const videoPath=id=>'/v1/videos/'+encodeURIComponent(id)+'/content';
async function preview(id){
  const n=epoch;const blob=await api(videoPath(id),null,'GET',true);if(n!==epoch)return;
  if(!blob.size||!blob.type.startsWith('video/'))throw Error('没有收到有效视频文件');
  if(videoUrl)URL.revokeObjectURL(videoUrl);videoUrl=URL.createObjectURL(blob);
  $('download').href=videoUrl;$('download').download=id+'.mp4';document.querySelector('video').src=videoUrl;$('player').showModal();
}
$('closePlayer').onclick=()=>$('player').close();$('player').onclose=()=>{const v=document.querySelector('video');v.pause();v.removeAttribute('src');v.load();URL.revokeObjectURL(videoUrl);videoUrl=null};
$('view').onclick=guard(async e=>{
  const {copy,retry}=e.target.dataset;
  if(copy){const url=server.baseUrl+videoPath(copy);try{await host.clipboard.writeText(url);notify('已复制接口地址，访问需携带本机 API Key')}catch{notify(url)}}
  if(retry?.startsWith('task_')){await host.storage.set('muse.video.'+retry,{pending:true,account:usePoolVideo()?'pool':selected});await render()}
});
const officialTried = new Set(), snapTried = new Set();
function autoSnapshot(id,tid){
  if(!tid||snapTried.has(id+':'+tid)||busy)return;
  snapTried.add(id+':'+tid);
  $('syncState').textContent='正在读取话题…';
  api(route(id)+'/history',{id:tid}).then(r=>{
    if(selected!==id||thread!==tid||tab!=='chat'||busy)return;
    $('syncState').textContent=`官网 · ${r.count} 条消息`;return render();
  }).catch(e=>{if(selected===id&&thread===tid)$('syncState').textContent=e.message});
}
function autoOfficial(id){
  if(officialTried.has(id)||busy||!server)return;
  officialTried.add(id);$('syncState').textContent='正在同步官网话题…';
  api(route(id)+'/history',{id:''}).then(r=>{
    if(selected!==id||tab!=='chat'||busy)return;
    $('syncState').textContent=`官网 · ${r.count} 个话题`;return render();
  }).catch(e=>{if(selected===id)$('syncState').textContent=e.message});
}
function openAccount(){
  const a=current();if(!a)return;
  $('acctTitle').textContent='账号 '+a.label+' · '+a.id;
  $('acctLabel').value=a.label;$('acctEnabled').checked=!!a.enabled;
  const provider=providerOf(a);
  fillProviders($('acctProvider'),provider);
  $('acctSiteUrl').value=provider==='custom'?(a.site_url||''):'';
  syncSiteRow($('acctProvider'),$('acctSiteRow'),$('acctSiteUrl'));
  $('acctProfileHint').textContent='浏览器资料 · '+(a.profile_dir||'自动分配');
  $('acctRoute').textContent=a.proxy?('代理 '+a.proxy.server):'默认网络';
  $('acctNote').textContent=a.note?'上次账号检测 · '+a.note:'';
  $('purgeProfile').checked=false;$('purgeProfile').disabled=!!a.profile_custom;
  $('accountDlg').querySelector('.error')?.remove();
  $('accountDlg').showModal();
}
$('fromAccountSettings').onclick=()=>{$('accountDlg').close();openSettings()};
$('account').onclick=openAccount;
$('closeAccount').onclick=()=>$('accountDlg').close();
$('accountDlg').onclose=()=>$('accountDlg').querySelector('.error')?.remove();
$('acctProvider').onchange=()=>syncSiteRow($('acctProvider'),$('acctSiteRow'),$('acctSiteUrl'));
$('acctProxy').onclick=()=>{const a=current();if(!a)return;$('accountDlg').close();openNetwork(a)};
$('accountForm').onsubmit=guard(async e=>{
  e.preventDefault();const a=current();if(!a)return;
  const label=$('acctLabel').value.trim()||a.label;
  const provider=$('acctProvider').value||'muse';
  const site_url=siteUrlFor($('acctProvider'),$('acctSiteUrl'));
  const patch={label};
  if(provider!==providerOf(a)||site_url!==(a.site_url||'')){patch.provider=provider;patch.site_url=site_url}
  if($('acctEnabled').checked!==!!a.enabled)patch.enabled=$('acctEnabled').checked;
  const button=e.submitter||$('accountForm').querySelector('[type=submit]');
  button.disabled=true;
  try{await api(route(a.id),patch,'PATCH');$('accountDlg').close();notify('账号设置已保存');await load(a.id)}
  finally{button.disabled=false}
});
$('deleteAccount').onclick=guard(async()=>{
  const a=current();if(!a)return;
  const purge=$('purgeProfile').checked;
  if(!confirm(`确定删除账号「${a.label}」？\n${purge?'将同时删除独立浏览器环境目录：'+(a.profile_dir||''):'独立浏览器环境目录会保留。'}\n此操作不可撤销。`))return;
  const res=await api(route(a.id)+'?purge_profile='+(purge?'true':'false'),null,'DELETE');
  $('accountDlg').close();notify(res.profile_removed?'账号与环境目录已删除':'账号已删除，环境目录已保留');await load();
});
$('exportCookieJson').onclick=guard(()=>{const a=current();if(a)return download(route(a.id)+'/cookies?format=json','muse-account-'+a.id+'.json')});
$('exportCookieTxt').onclick=guard(()=>{const a=current();if(a)return download(route(a.id)+'/cookies?format=txt','muse-cookie-'+a.id+'.txt')});
$('updateCookie').onclick=()=>{const a=current();if(!a)return;$('accountDlg').close();openCookieImport(a.id)};
$('webLoginAccount').onclick=()=>{const a=current();if(!a)return;$('accountDlg').close();login(a.id)};
$('exportAccounts').onclick=guard(()=>download('/admin/accounts/export?format=json','muse-accounts.json'));
$('copyCookieHeader').onclick=guard(async()=>{const a=current();if(!a)return;const cookies=await isoCookieHeader(a);const header=Object.entries(cookies).map(([k,v])=>k+'='+v).join('; ');if(!header)throw Error('该账号还没有可复制的 Cookie');await host.clipboard.writeText(header);notify('已复制 Cookie 请求头（'+Object.keys(cookies).length+' 项）')});

function openCookieImport(target=''){
  const sel=$('cookieTarget');
  sel.replaceChildren(new Option('新增账号',''),...accounts.map(a=>new Option(a.label+'（'+a.id+'）',a.id)));
  sel.value=accounts.some(a=>a.id===target)?target:'';
  $('cookieText').value='';$('cookieFile').value='';$('cookieLabel').value='';
  fillProviders($('cookieProvider'),'muse');$('cookieSiteUrl').value='';
  $('cookieForm').querySelector('.error')?.remove();
  toggleCookieFields();$('cookieImport').showModal();
}
function toggleCookieFields(){
  const isNew=!$('cookieTarget').value;
  $('cookieLabelRow').hidden=!isNew;
  $('cookieProviderRow').hidden=!isNew;
  $('cookieSiteRow').hidden=!isNew||$('cookieProvider').value!=='custom';
  if(!$('cookieSiteRow').hidden&&!$('cookieSiteUrl').value)$('cookieSiteUrl').value='https://';
}
$('cookieTarget').onchange=toggleCookieFields;
$('cookieProvider').onchange=toggleCookieFields;
$('importCookie').onclick=()=>openCookieImport('');
$('closeCookie').onclick=$('cancelCookie').onclick=()=>$('cookieImport').close();
$('cookieImport').onclose=()=>{$('cookieForm').querySelector('.error')?.remove()};
$('pickCookie').onclick=()=>$('cookieFile').click();
$('cookieFile').onchange=guard(async e=>{
  const f=e.target.files[0];e.target.value='';if(!f)return;
  if(f.size>5*1024*1024)throw Error('文件请小于 5 MB');
  $('cookieText').value=await f.text();
});
$('cookieForm').onsubmit=guard(async e=>{
  e.preventDefault();
  const target=$('cookieTarget').value,raw=$('cookieText').value.trim();
  if(!raw)throw Error('请粘贴 Cookie 内容或选择文件');
  let parsed=null;try{parsed=JSON.parse(raw)}catch{}
  const label=$('cookieLabel').value.trim();
  const provided=$('cookieProvider').value||'muse';
  const providedSite=target?'':siteUrlFor($('cookieProvider'),$('cookieSiteUrl'));
  let count=0,importedIds=[],skipped=0;
  if(!parsed&&!target&&raw.includes('\n')){
    const lines=raw.split(/\r?\n/).map(line=>line.trim()).filter(Boolean);
    if(lines.length>1&&lines.every(line=>/(^|;\s*)hatch_sess=/.test(line)))parsed=lines.map(cookie_header=>({cookie_header}));
  }
  if(!parsed){
    if(target){const r=await api(route(target)+'/cookies',{cookie_header:raw});importedIds.push(r?.id||target);count=1}
    else{const r=await api('/admin/accounts',{label,cookie_header:raw,provider:provided,site_url:providedSite});importedIds.push(r?.added?.[0]?.id||'');count=r.count||1;if(r.warning)notify(r.warning)}
  }else{
    let items=Array.isArray(parsed)?parsed:Array.isArray(parsed.accounts)?parsed.accounts:[parsed];
    items=items.filter(x=>x&&typeof x==='object');
    if(!items.length)throw Error('JSON 中没有可导入的账号数据');
    if(target&&items.length!==1)throw Error('更新单一账号时请选择一份 Cookie');
    for(const item of items){
      try{
      const cookies=(item.cookies&&typeof item.cookies==='object')?item.cookies:(item.cookie_header?{}:item);
      const header=item.cookie_header||'',exp=item.cookies_exp||item.expires||{};
      const itemProvider=item.provider||provided;
      const itemSite=item.site_url||(itemProvider==='custom'?providedSite:((PROVIDERS[itemProvider]||{}).url||''));
      if(target){
        const r=await api(route(target)+'/cookies',{cookies,cookie_header:header,expires:exp});
        importedIds.push(r?.id||target);
      } else if(item.cookies||item.cookie_header||item.proxy||item.label||item.enabled===false||item.provider){
        const r=await api('/admin/accounts/import',{format:'muse2api-accounts',version:1,accounts:[{
          label:label||item.label||'',cookies:item.cookies||{},cookie_header:header,cookies_exp:exp,
          enabled:item.enabled!==false,proxy:item.proxy||null,
          provider:itemProvider,site_url:itemSite
        }]});
        importedIds.push(r?.added?.[0]?.id||'');
      }else{
        const r=await api('/admin/accounts',{label,cookie_header:header,cookies:cookies||{},expires:exp,provider:itemProvider,site_url:itemSite});
        importedIds.push(r?.added?.[0]?.id||'');
      }
      count++;
      }catch(error){
        if(items.length>1&&/已存在/.test(error.message)){skipped++;continue}
        if(count)await load();
        throw Error((count?'已导入 '+count+' 个账号，后续导入失败 · ':'')+error.message);
      }
    }
    if(!count&&skipped)throw Error('这些账号已存在，无需重复导入');
  }
  $('cookieImport').close();
  // 导入的是现成登录 Cookie：清掉旧分区，直接打开该账号的独立网页，并校验会话与额度。
  importedIds=[...new Set(importedIds.filter(Boolean))];
  for(const id of importedIds)await isoResetAccountView(id);
  const focus=importedIds[0]||target||'';
  if(focus){switchDraft('browser',focus,groupId);tab='browser';autoOpenBrowser=true;document.body.classList.remove('browse')}
  await load(focus||undefined);
  notify(`已导入 / 更新 ${count} 个账号的 Cookie${skipped?'，跳过 '+skipped+' 个重复项':''}，正在校验登录状态与额度…`);
  await verifyAccounts(importedIds.filter(id=>accounts.some(a=>a.id===id&&a.enabled&&providerOf(a)==='muse')));
});

// 导入后真实校验会话（同时刷新额度），让用户直接看到账号是否可用。
async function verifyAccounts(ids){
  if(!ids||!ids.length)return;
  ids.forEach(id=>checkingIds.add(id));drawList();
  const results=[],queue=[...ids];
  async function verifyNext(){
    while(queue.length){
      const id=queue.shift();
      try{
      const r=await api(route(id)+'/test',{});
      results.push({id,ok:r?.ok!==false,message:r?.message||(r?.ok?'会话有效':'校验失败')});
    }catch(e){results.push({id,ok:false,message:e.message||'校验失败'})}
      checkingIds.delete(id);drawList();
    }
  }
  await Promise.all([verifyNext(),verifyNext()]);
  await syncAccountData(true);
  const failed=results.filter(r=>!r.ok);
  if(failed.length)notify(`账号校验失败：${failed[0].message}`);
  else notify(`账号校验通过（${results.length} 个）：会话有效，额度已更新`);
}

// ===== 独立网页：宿主渲染层真实 <webview>（软件内直接登录/操作），Cookie 与账号池双向同步 =====
const ISOLATED_EPHEMERAL_COOKIES=new Set(['hatch_native_auth_csrf','hatch_native_auth_state','hatch_native_auth_temp','hatch_native_auth_save_login','hatch_native_auth_provider_sso','hatch_native_auth_provider_disclosure','hatch_native_auth_provider_completion','oauth_csrf_token','hatch_post_login_oauth_url']);
var isoStageTimer=null, isoStageSig='';
function watchIsoStage(){
  // 宿主布局变化时 iframe 内 window resize / ResizeObserver 都不可靠；每 500ms 对比一次舞台尺寸，变了就重新对齐 webview。
  if(isoStageTimer||!isolatedReady())return;
  isoStageTimer=setInterval(()=>{
    if(!isolatedReady()||!isoState.open||!isoState.key)return;
    const stage=$('browserStage');if(!stage)return;
    const b=isoElementRect(stage);if(!b)return;
    const sig=isoState.key+':'+b.x+','+b.y+','+b.width+','+b.height;
    if(sig===isoStageSig)return;
    isoStageSig=sig;
    host.isolatedWeb.setBounds(isoState.key,b).catch(()=>{});
  },500);
}
function isolatedReady(){
  return Boolean(host&&host.isolatedWeb&&typeof host.isolatedWeb.supported==='function'&&host.isolatedWeb.supported());
}
function isoElementRect(el){
  if(!el)return null;
  const r=el.getBoundingClientRect();
  if(!r.width||!r.height)return null;
  return {x:Math.round(r.left),y:Math.round(r.top),width:Math.round(r.width),height:Math.round(r.height)};
}
function isoCookiesFromList(list,knownExp){
  const cookies={},expires={};
  for(const c of (list||[])){
    if(!c||!c.name||!c.value||ISOLATED_EPHEMERAL_COOKIES.has(c.name))continue;
    cookies[c.name]=String(c.value);
    const exp=Number(c.expirationDate);
    if(Number.isFinite(exp)&&exp>0)expires[c.name]=Math.round(exp);
    else if(knownExp&&Number.isFinite(Number(knownExp[c.name])))expires[c.name]=Math.round(Number(knownExp[c.name]));
  }
  return {cookies,expires};
}
function isoSignature(cookies){
  return Object.keys(cookies).sort().map(k=>k+'='+cookies[k]).join('\n');
}
function isoCookieList(cookies,expires,site){
  const https=/^https:/i.test(site);
  return Object.entries(cookies).map(([name,value])=>{
    const item={name,value,url:site,path:'/',secure:https||/^__(Host|Secure)-/.test(name)};
    if(expires&&Number.isFinite(expires[name]))item.expirationDate=expires[name];
    return item;
  });
}
async function isoExportAccount(aid){
  const res=await api(route(aid)+'/cookies');
  const item=(res&&res.accounts&&res.accounts[0])||{};
  return {cookies:item.cookies||{},expires:item.cookies_exp||{}};
}
const isoSkipSeed=new Set();
function isoKeyOf(aid){return 'acct-'+String(aid||'').replace(/[^A-Za-z0-9._-]/g,'').slice(0,60)}
// 导入/更新 Cookie 后清空该账号的独立网页分区，避免旧会话让网页停在登录页。
async function isoResetAccountView(aid){
  const key=isoKeyOf(aid);
  isoSkipSeed.delete(aid);
  if(isoState.key===key){stopIsoPoll();isoState={aid:'',key:'',site:'',url:'',open:false,baseSig:''};browserAid='';}
  if(!isolatedReady())return;
  await host.isolatedWeb.close(key).catch(()=>{});
  await host.isolatedWeb.clearData(key).catch(()=>{});
  await host.isolatedWeb.cookies.clear(key).catch(()=>{});
}
async function isoSeedFromAccount(a,key,site){
  if(isoSkipSeed.has(a.id))return {cookies:{},expires:{}};
  const muse=providerOf(a)==='muse';
  const cur=isoCookiesFromList(((await host.isolatedWeb.cookies.get(key,[site]))||{}).cookies);
  const pool=await isoExportAccount(a.id).catch(()=>({cookies:{},expires:{}}));
  const poolCookies=pool.cookies||{};
  const hasPool=muse?Boolean(poolCookies.hatch_sess):Object.keys(poolCookies).length>0;
  const hasCur=muse?Boolean(cur.cookies.hatch_sess):Object.keys(cur.cookies).length>0;
  const same=hasPool&&hasCur&&(muse?cur.cookies.hatch_sess===poolCookies.hatch_sess:isoSignature(cur.cookies)===isoSignature(poolCookies));
  // 账号池有登录态且与分区里的会话不一致（刚导入/更新 Cookie）时，以账号池为准覆盖。
  if(hasPool&&!same){
    const list=isoCookieList(poolCookies,pool.expires,site);
    if(list.length)await host.isolatedWeb.cookies.set(key,list,site);
    return isoCookiesFromList(list.map(c=>({name:c.name,value:c.value,expirationDate:c.expirationDate})));
  }
  return cur;
}
async function isoCookieHeader(a){
  const key='acct-'+String(a.id||'').replace(/[^A-Za-z0-9._-]/g,'').slice(0,60);
  const site=siteUrlOf(a)||'https://muse.ai/';
  if(isolatedReady()){
    try{const web=await host.isolatedWeb.cookies.get(key,[site]);const list=isoCookiesFromList((web&&web.cookies)||[]).cookies;if(Object.keys(list).length)return list}catch{/* 分区尚未就绪，回退账号池 */}
  }
  const pool=await isoExportAccount(a.id).catch(()=>({cookies:{},expires:{}}));
  return pool.cookies||{};
}
async function isoPushToAccount(a,key,site,silent=false){
  const web=isoCookiesFromList(((await host.isolatedWeb.cookies.get(key,[site]))||{}).cookies);
  const names=Object.keys(web.cookies);
  if(!names.length){if(!silent)notify('网页里尚未检测到登录 Cookie，请先在网页里完成登录');return 0}
  if(providerOf(a)==='muse'&&!web.cookies.hatch_sess)throw Error('尚未检测到 Muse 登录会话（hatch_sess），请先在网页里完成登录');
  const pool=await isoExportAccount(a.id).catch(()=>({cookies:{},expires:{}}));
  await api(route(a.id)+'/cookies',{cookies:{...pool.cookies,...web.cookies},expires:{...pool.expires,...web.expires}});
  isoSkipSeed.delete(a.id);
  return names.length;
}

let browserAid='', browserSeq=0, browserTimer=null, browserBlob='', browserMeta={width:1120,height:760};
let isoState={aid:'',key:'',site:'',url:'',open:false,baseSig:''}, isoPoll=null, isoEventOff=null, loginIso=null;

function stopBrowser(){
  browserSeq++;clearTimeout(browserTimer);browserTimer=null;
  if(browserBlob){URL.revokeObjectURL(browserBlob);browserBlob='';}
}
function stopIsoPoll(){clearInterval(isoPoll);isoPoll=null;}
function closeIsoActive(closeHost=true){
  stopIsoPoll();
  if(isoEventOff){try{isoEventOff()}catch{/* 已解除 */}isoEventOff=null;}
  const had=isoState.open||isoState.key;
  isoState={aid:'',key:'',site:'',url:'',open:false,baseSig:''};
  if(closeHost&&had&&isolatedReady())host.isolatedWeb.close().catch(()=>{});
}
async function refreshIsoBaseline(a,key,site){
  try{
    const web=isoCookiesFromList(((await host.isolatedWeb.cookies.get(key,[site]))||{}).cookies);
    if(isoState.key===key)isoState.baseSig=isoSignature(web.cookies);
  }catch{/* 分区尚未就绪，下一轮同步再建立基线 */}
}
let openSerial=0;
async function openIsoBrowser(a,key,site,url){
  const target=url||site,serial=++openSerial;
  const active=()=>serial===openSerial&&tab==='browser'&&selected===a.id;
  const bounds=isoElementRect($('browserStage'));
  if(!bounds)throw Error('网页区域尚未就绪，请稍后重试');
  const wait=$('browserWait');if(wait){wait.hidden=false;wait.textContent='正在打开账号独立网页…'}
  const btn=$('browserOpen');if(btn)btn.disabled=true;
  try{
    await isoSeedFromAccount(a,key,site);
    if(!active())return;
    await host.isolatedWeb.open({key,url:target,title:providerName(a)+' · '+a.label,bounds});
    if(!active()){
      if(tab!=='browser'||selected!==a.id)await host.isolatedWeb.close(key).catch(()=>{});
      syncIsoOverlay();return;
    }
    isoState.open=true;isoState.aid=a.id;isoState.key=key;isoState.site=site;isoState.url=target;
    syncIsoOverlay();
    if($('browserWait'))$('browserWait').hidden=true;
    const input=$('browserUrl');if(input&&(!input.value||url))input.value=target;
    updateBrowserStatus({state:'ready',url:target,title:providerName(a)+' 官网',profile_dir:'软件内隔离网页 · '+key});
  }catch(e){
    if(active()&&wait){wait.textContent='网页打开失败，点右上角「⋯ → 打开官网首页」重试。'+e.message;wait.hidden=false}
    throw e;
  }finally{if(btn)btn.disabled=false}
}
function startIsoLoop(a,key,site){
  stopIsoPoll();
  if(!isolatedReady())return;
  const tick=async()=>{
    if(!isoState.open||isoState.key!==key||selected!==a.id||tab!=='browser')return;
    try{
      const web=isoCookiesFromList(((await host.isolatedWeb.cookies.get(key,[site]))||{}).cookies);
      if(isoState.key!==key||selected!==a.id||tab!=='browser')return;
      const sig=isoSignature(web.cookies);
      if(!Object.keys(web.cookies).length||sig===isoState.baseSig)return;
      if(providerOf(a)==='muse'&&!web.cookies.hatch_sess)return;
      await isoPushToAccount(a,key,site,true);
      if(isoState.key!==key)return;
      isoState.baseSig=sig;
      const msg=$('browserMessage');if(msg){msg.hidden=false;msg.textContent='已自动把网页登录态同步到账号池，反代接口现在可用。'}
    }catch{/* 账号使用中/暂停时后端会拒绝，下一轮自动重试 */}
  };
  isoPoll=setInterval(tick,2500);
}

function browserPoint(e){
  const img=$('browserShot');if(!img)return null;
  const r=img.getBoundingClientRect();if(!r.width||!r.height)return null;
  return {x:Math.round(Math.max(0,Math.min(1,(e.clientX-r.left)/r.width))*browserMeta.width),
          y:Math.round(Math.max(0,Math.min(1,(e.clientY-r.top)/r.height))*browserMeta.height)};
}
function browserInput(payload){
  if(!browserAid||!server)return;
  api(route(browserAid)+'/browser/input',payload).catch(e=>{const el=$('browserError');if(el){el.hidden=false;el.textContent='浏览器操作失败：'+e.message}});
}
$('view').addEventListener('click',e=>{
  const st=e.target.closest('#browserStage');if(!st)return;
  const p=browserPoint(e);if(!p)return;
  st.focus({preventScroll:true});browserInput({type:'click',...p});
});
$('view').addEventListener('wheel',e=>{
  const st=e.target.closest('#browserStage');if(!st)return;
  const p=browserPoint(e);if(!p)return;e.preventDefault();browserInput({type:'wheel',...p,deltaY:Math.round(e.deltaY)});
},{passive:false});
$('view').addEventListener('paste',e=>{
  if(!e.target.closest('#browserStage'))return;
  const text=e.clipboardData?.getData('text/plain');if(text){e.preventDefault();browserInput({type:'text',text})}
});
$('view').addEventListener('keydown',e=>{
  const st=e.target.closest('#browserStage');if(!st||e.isComposing||e.ctrlKey||e.metaKey||e.altKey)return;
  const special=['Enter','Tab','Backspace','Escape','Delete','ArrowLeft','ArrowRight','ArrowUp','ArrowDown'];
  if(special.includes(e.key)){e.preventDefault();browserInput({type:'key',key:e.key});}
  else if(e.key.length===1){e.preventDefault();browserInput({type:'text',text:e.key});}
});
function updateBrowserStatus(s){
  const meta=$('browserMeta');if(!meta)return;
  const st={ready:'已就绪',chatting:'正在对话',stopped:'未打开'}[s.state]||s.state||'未知';
  meta.textContent=[`状态：${st}${s.busy?'（对话中）':''}`,`地址：${s.url||'—'}`,s.title?'标题：'+s.title:'',`目录：${s.profile_dir||'—'}`,s.proxy?.server?'代理：'+s.proxy.server:'网络：默认网络'].filter(Boolean).join(' · ');
  const err=$('browserError');
  if(err){if(s.error){err.hidden=false;err.textContent='错误：'+s.error}else{err.hidden=true;err.textContent=''}}
  const msg=$('browserMessage');if(msg){msg.textContent=s.message||'';msg.hidden=!s.message}
  const wait=$('browserWait');if(wait&&$('browserShot')&&!s.running&&!$('browserOpen')?.disabled){wait.hidden=false;wait.textContent=s.error?'启动失败：'+s.error:'尚未打开该账号的独立浏览器';}
  const input=$('browserUrl');if(input&&s.url&&!input.value&&document.activeElement!==input)input.value=s.url;
}
function startBrowserLoop(aid){
  const seq=++browserSeq;
  const alive=()=>seq===browserSeq&&selected===aid&&tab==='browser';
  const tick=async()=>{
    if(!alive())return;
    try{
      const s=await api(route(aid)+'/browser/status');
      if(!alive())return;
      updateBrowserStatus(s);
      if(s.running){
        if(s.viewport&&s.viewport.width)browserMeta=s.viewport;
        const r=await fetch(server.baseUrl+route(aid)+'/browser/frame',{headers:{Authorization:'Bearer '+server.apiKey},cache:'no-store'});
        if(r.ok&&alive()){
          const url=URL.createObjectURL(await r.blob()),img=$('browserShot');
          if(img&&img.isConnected)await new Promise(done=>{
            img.onload=()=>{if(browserBlob)URL.revokeObjectURL(browserBlob);browserBlob=url;const w=$('browserWait');if(w)w.hidden=true;done()};
            img.onerror=()=>{URL.revokeObjectURL(url);done()};
            img.src=url;
          });
          else URL.revokeObjectURL(url);
        }
        if(alive())browserTimer=setTimeout(tick,400);
        return;
      }
    }catch(e){
      if(alive()){const el=$('browserError');if(el){el.hidden=false;el.textContent=e.message}}
    }
    if(alive())browserTimer=setTimeout(tick,1200);
  };
  tick();
}
function legacyBrowserView(a,n){
  // 旧客户端降级：宿主不支持 isolated-web 时沿用后台浏览器截图 + 坐标注入（兼容路径）。
  if(!a){
    empty('登录后使用独立浏览器','每个账号都有独立隔离的浏览器环境、独立 Cookie 和独立会话。','<button data-click="login" class="accent">＋ 一键登录</button>');
    return;
  }
  $('view').innerHTML=`<div class="browser-head">
    <div class="bar"><span class="bar browser-actions">
      <button id="browserOpen" class="accent">打开官网</button>
      <button id="browserReload">刷新</button>
      <button id="browserSync" title="把浏览器里的最新登录 Cookie 同步回账号">同步 Cookie</button>
      <button id="browserClose">关闭网页</button>
    </span></div>
    <details><summary>环境详情</summary><small id="browserMeta"></small></details>
    <p id="browserError" class="error-text" hidden></p>
    <p id="browserMessage" hidden></p>
  </div>
  <div id="browserStage" tabindex="0" role="application" aria-label="${esc(providerName(a))} 账号独立浏览器">
    <img id="browserShot" alt="${esc(providerName(a))} 账号独立浏览器画面" draggable="false">
    <span id="browserWait">尚未打开该账号的独立浏览器</span>
  </div>
  <div class="bar browser-urlbar"><input id="browserUrl" placeholder="${esc(siteUrlOf(a)||'https://')}" autocomplete="off" aria-label="浏览器地址"><button id="browserGo">跳转</button></div>
  <form id="webType" class="bar"><input id="webInput" placeholder="点击网页输入框后，在此输入中文或粘贴文字" aria-label="向网页输入文字"><button>输入到网页</button></form>`;
  $('webType').onsubmit=guard(async e=>{
    e.preventDefault();const input=$('webInput');if(!input.value)return;
    await api(route(a.id)+'/browser/input',{type:'text',text:input.value});input.value='';$('browserStage').focus();
  });
  $('browserOpen').onclick=guard(async()=>{
    const b=$('browserOpen');b.disabled=true;const w=$('browserWait');w.hidden=false;w.textContent='正在启动该账号的独立浏览器…';
    try{await api(route(a.id)+'/browser/open',{})}catch(e){w.textContent=e.message;throw e}finally{b.disabled=false}
  });
  $('browserReload').onclick=guard(async()=>{await api(route(a.id)+'/browser/input',{type:'reload'});notify('已刷新该账号浏览器页面')});
  $('browserSync').onclick=guard(async()=>{const r=await api(route(a.id)+'/browser/cookies/sync',{});notify(typeof r.synced==='number'?`已同步 ${r.synced} 个登录 Cookie`:'已同步登录 Cookie');await load(a.id)});
  $('browserClose').onclick=guard(async()=>{await api(route(a.id)+'/browser/close',{});stopBrowser();notify('已关闭该账号的独立浏览器');await load(a.id)});
  $('browserGo').onclick=guard(async()=>{const url=$('browserUrl').value.trim();if(!/^https?:\/\//i.test(url))throw Error('请输入 http(s) 开头的网址');await api(route(a.id)+'/browser/open',{url})});
  $('browserUrl').onkeydown=e=>{if(e.key==='Enter'&&!e.isComposing){e.preventDefault();$('browserGo').click()}};
  stopBrowser();browserAid=a.id;startBrowserLoop(a.id);
  if(autoOpenBrowser){autoOpenBrowser=false;$('browserOpen').click()}

}


// 空态与列表加号均使用网页登录。
function quickLogin(){login();}
function isolatedBrowserView(a){
  const site=siteUrlOf(a)||'https://muse.ai/';
  const key='acct-'+String(a.id||'').replace(/[^A-Za-z0-9._-]/g,'').slice(0,60);
  if(isoEventOff){isoEventOff();isoEventOff=null}
  $('view').classList.add('iso-mode');$('view').innerHTML=`<div class="iso-shell">
    <span class="iso-tools">
      <button id="browserReload" class="icon" title="刷新网页" aria-label="刷新网页">${glyph("refreshIcon")}</button>
      <details class="iso-more" id="browserMore">
        <summary class="icon" title="更多操作" aria-label="更多操作">⋯</summary>
        <div class="iso-menu">
          <button data-click="account" type="button">账号设置</button>
          <button type="button" id="browserProxy">代理与出口 IP</button>
          <button id="browserBack"  type="button">← 后退</button>
          <button id="browserOpen" type="button">打开官网首页</button>
          <button id="browserSync" type="button">同步 Cookie 到账号池</button>
          <button id="browserCopyCookie" type="button">复制 Cookie</button>
          <button id="browserReset" type="button">清理会话重登</button>
          <button id="browserClose" type="button">关闭网页</button>
          <form id="browserGoForm" class="iso-go"><input id="browserUrl" autocomplete="off" aria-label="浏览器地址" placeholder="${esc(site)}"><button id="browserGo" type="submit">转到</button></form>
        </div>
      </details>
    </span>
  <p id="browserError" class="iso-error error-text" hidden></p>
  <p id="browserMessage" class="iso-error" hidden></p>
  <small id="browserMeta" hidden></small>
  <div id="browserStage" tabindex="0" role="application" aria-label="${esc(providerName(a))} 账号独立浏览器">
    <span id="browserWait">正在打开账号独立网页…</span>
  </div>
</div>`;
  $('actions').append(document.querySelector('.iso-tools'));
  $('browserProxy').onclick=()=>$('network').click();
  const clearError=()=>{const el=$('browserError');if(el){el.hidden=true;el.textContent=''}};
  $('browserOpen').onclick=guard(async()=>{
    clearError();
    if(isoState.open&&isoState.key===key){
      isoState.url=site;
      await host.isolatedWeb.navigate(site);
      const input=$('browserUrl');if(input)input.value=site;
    }else{
      await openIsoBrowser(a,key,site);
    }
    if(isoState.key!==key)return;
    await refreshIsoBaseline(a,key,site);
    if(isoState.key===key)startIsoLoop(a,key,site);
  });
  $('browserBack').onclick=()=>host.isolatedWeb.back().catch(e=>notify(e.message));
  $('browserReload').onclick=()=>!isoState.open?$('browserOpen').click():host.isolatedWeb.reload().then(()=>notify('已刷新该账号独立网页')).catch(e=>notify(e.message));
  $('browserCopyCookie').onclick=guard(async()=>{
    const cookies=await isoCookieHeader(a);
    const header=Object.entries(cookies).map(([k,v])=>k+'='+v).join('; ');
    if(!header)throw Error('该账号还没有可复制的 Cookie');
    await host.clipboard.writeText(header);
    notify('已复制 Cookie 请求头（'+Object.keys(cookies).length+' 项）');
  });
  $('browserReset').onclick=guard(async()=>{
    isoSkipSeed.add(a.id);
    await host.isolatedWeb.clearData(key).catch(()=>{});
    await host.isolatedWeb.cookies.clear(key).catch(()=>{});
    isoState.baseSig='';
    await host.isolatedWeb.navigate(site);
    const input=$('browserUrl');if(input)input.value=site;
    notify('已清理该账号的网页会话，请在页面里重新登录');
  });
  $('browserSync').onclick=guard(async()=>{
    const count=await isoPushToAccount(a,key,site,false);
    await refreshIsoBaseline(a,key,site);
    notify(`已同步 ${count} 个登录 Cookie 到账号池，反代接口已可使用`);
    await load(a.id);
  });
  $('browserClose').onclick=guard(async()=>{
    ++openSerial;stopIsoPoll();
    if(isoState.key===key)isoState={aid:'',key:'',site:'',url:'',open:false,baseSig:''};
    await host.isolatedWeb.close().catch(()=>{});
    const wait=$('browserWait');if(wait){wait.hidden=false;wait.textContent='已关闭独立网页。点击右上角「⋯ → 打开官网首页」重新打开。'}
    updateBrowserStatus({state:'stopped'});
    notify('已关闭该账号的独立网页');
  });
  $('browserGoForm').onsubmit=guard(async e=>{
    e.preventDefault();$('browserMore').open=false;
    const url=$('browserUrl').value.trim();if(!/^https?:\/\//i.test(url))throw Error('请输入 http(s) 开头的网址');
    clearError();
    if(isoState.open&&isoState.key===key){
      isoState.url=url;
      await host.isolatedWeb.navigate(url);
    }else{
      await openIsoBrowser(a,key,site,url);
      if(isoState.key!==key)return;
      await refreshIsoBaseline(a,key,site);
      if(isoState.key===key)startIsoLoop(a,key,site);
    }
  });
  $('browserUrl').onkeydown=e=>{if(e.key==='Enter'&&!e.isComposing){e.preventDefault();$('browserGo').click()}};
  $('browserMore').addEventListener('click',e=>{if(e.target.closest('.iso-menu button')&&!e.target.closest('.iso-go'))$('browserMore').open=false});
  browserAid=a.id;
  isoEventOff=host.on('isolated-web',payload=>{
    if(!payload||payload.key!==key)return;
    const input=$('browserUrl');if(input&&payload.url&&document.activeElement!==input)input.value=payload.url;
    if(payload.url&&isoState.key===key)isoState.url=payload.url;
    const err=$('browserError');
    if(err){if(payload.error){err.hidden=false;err.textContent='错误：'+payload.error+'（可点「清理会话重登」重试）'}else{err.hidden=true;err.textContent=''}}
    const wait=$('browserWait');if(wait&&isoState.open)wait.hidden=true;
    updateBrowserStatus({state:payload.loading?'正在加载':(payload.error?'加载失败':'已就绪'),url:payload.url||'',title:payload.title||'',profile_dir:'软件内隔离网页 · '+key});
  });
  if(isoState.open&&isoState.aid===a.id&&isoState.key===key){
    const bounds=isoElementRect($('browserStage'));
    if(bounds)host.isolatedWeb.show(key,bounds).catch(()=>{});
    startIsoLoop(a,key,site);
    const input=$('browserUrl');if(input&&isoState.url)input.value=isoState.url;
    const wait=$('browserWait');if(wait)wait.hidden=true;
  }else{
    updateBrowserStatus({state:'stopped',profile_dir:'软件内隔离网页 · '+key});
  }
  watchIsoStage();
  if(autoOpenBrowser){autoOpenBrowser=false;$('browserOpen').click()}
}
function browserView(a,n){
  if(!a){
    empty('还没有账号','每个账号都有独立隔离的浏览器环境、独立 Cookie 和独立会话。','<button data-click="quickLogin" class="accent">＋ 网页登录</button>');
    return;
  }
  if(isolatedReady())return isolatedBrowserView(a);
  return legacyBrowserView(a,n);
}
function showIsolated(key,id){
  if(!isolatedReady()||!key)return;
  const bounds=isoElementRect($(id));if(!bounds)return;
  host.isolatedWeb.show(key,bounds).catch(()=>{});
}
function syncIsoOverlay(){
  if(!isolatedReady())return;
  if(loginIso&&loginIso.key){
    if($('login').open&&!$('webLogin').hidden){showIsolated(loginIso.key,'loginViewport');return}
  }
  if(document.querySelector('dialog[open],details.iso-more[open]')){host.isolatedWeb.hide().catch(()=>{});return}
  if(document.body.classList.contains('browse')&&matchMedia('(max-width:820px)').matches){host.isolatedWeb.hide().catch(()=>{});return}
  if(tab==='browser'&&isoState.open&&isoState.key){showIsolated(isoState.key,'browserStage')}
}
new MutationObserver(syncIsoOverlay).observe(document.body,{attributes:true,subtree:true,attributeFilter:['open']});
window.addEventListener('resize',()=>{
  if(!isolatedReady())return;
  if(loginIso&&loginIso.key&&$('login').open){const b=isoElementRect($('loginViewport'));if(b)host.isolatedWeb.setBounds(loginIso.key,b).catch(()=>{});return}
  if(tab==='browser'&&isoState.open&&isoState.key){const b=isoElementRect($('browserStage'));if(b)host.isolatedWeb.setBounds(isoState.key,b).catch(()=>{});}
});
document.addEventListener('click',e=>{const m=document.querySelector('details.iso-more[open]');if(m&&!m.contains(e.target))m.open=false},{passive:true});
$('view').addEventListener('scroll',()=>{
  if(tab!=='browser'||!isoState.open||!isolatedReady())return;
  const b=isoElementRect($('browserStage'));if(b)host.isolatedWeb.setBounds(isoState.key,b).catch(()=>{});
},{passive:true});
if($('login'))$('login').addEventListener('scroll',()=>{
  if(!loginIso||!loginIso.key||!$('login').open)return;
  const b=isoElementRect($('loginViewport'));if(b)host.isolatedWeb.setBounds(loginIso.key,b).catch(()=>{});
},{passive:true});

