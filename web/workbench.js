// Desktop layout and account views. Only explicit refreshes contact the upstream.
const glyph=name=>`<svg aria-hidden="true"><use href="#${name}"/></svg>`;
const deskPrefs={pins:[],theme:'system',folded:false};
let providerFilter='',statusFilter='',usageId='',probing=false;
const narrow=()=>matchMedia('(max-width:820px)').matches;
function saveDesk(){host.storage.set('muse.desk',deskPrefs).catch(e=>notify(e.message))}
function applyDesk(){
  document.body.dataset.theme=deskPrefs.theme;
  document.body.classList.toggle('folded',deskPrefs.folded);
  for(const b of $('themes').children)b.ariaPressed=String(b.dataset.theme===deskPrefs.theme);
}
async function restoreWorkbench(){
  const prefs=await host.storage.get('muse.desk').catch(()=>null);
  if(Array.isArray(prefs?.pins))deskPrefs.pins=prefs.pins;
  if(['system','light','dark'].includes(prefs?.theme))deskPrefs.theme=prefs.theme;
  deskPrefs.folded=prefs?.folded===true;
  applyDesk();
}
function setBrowse(open){
  if(!narrow()){deskPrefs.folded=!open;applyDesk();saveDesk()}
  document.body.classList.toggle('browse',open&&narrow());
  requestAnimationFrame(syncIsoOverlay);
}
function syncLayout(){
  document.body.dataset.page=tab;
  $('accountSidebar').hidden=tab==='group';$('groupSidebar').hidden=tab!=='group';
  $('atMenu').hidden=$('memberBar').hidden=true;
  $('list').title=tab==='group'?'群聊列表':'账号列表';
  for(const b of document.querySelectorAll('.top-links [data-tab]'))b.ariaPressed=String(tab===b.dataset.tab);
  if(tab==='group')drawRoomList();
}
$('list').onclick=()=>setBrowse(narrow()?!document.body.classList.contains('browse'):deskPrefs.folded);
$('themes').onclick=e=>{const b=e.target.closest('button');if(b){deskPrefs.theme=b.dataset.theme;applyDesk();saveDesk()}};
$('contacts').onclick=guard(async()=>{
  if(tab==='group')await change('browser');
  setBrowse(true);$('query').focus();
});
$('proxyLink').onclick=()=>$('network').click();
$('refresh').onclick=guard(async()=>{
  if(!server)return boot();
  if(busy)return;
  await load();notify('已刷新本机数据');
});
$('query').oninput=drawList;
function hideSideMenus(){$('folderMenu').hidden=$('filterMenu').hidden=true}
for(const [id,menu] of [['folders','folderMenu'],['filter','filterMenu']]){
  $(id).onclick=()=>{const open=$(menu).hidden;hideSideMenus();$(menu).hidden=!open};
}
document.addEventListener('click',e=>{if(!e.target.closest('#filter,#folders'))hideSideMenus()});
$('sort').onclick=()=>{sorting=!sorting;drawList()};
$('resetFilter').onclick=()=>{sorting=false;providerFilter=statusFilter=$('query').value='';drawList()};
const accountFilters={'':'全部账号',available:'可用',busy:'使用中',issue:'暂停或失效',off:'未启用',pins:'已置顶'};
function renderFilters(){
  const providers=[...new Set(accounts.map(providerOf))];
  if(!providers.includes(providerFilter))providerFilter='';
  $('providerFilters').innerHTML=['',...providers].map(k=>`<button data-provider="${esc(k)}" aria-pressed="${providerFilter===k}">${k?esc(providerName({provider:k})):'全部平台'} <small>${k?accounts.filter(a=>providerOf(a)===k).length:accounts.length}</small></button>`).join('');
  $('statusFilters').innerHTML=Object.entries(accountFilters).map(([k,v])=>`<button data-filter="${k}" aria-pressed="${k===statusFilter}">${v}</button>`).join('');
  $('sort').ariaPressed=String(sorting);
  $('filter').ariaPressed=String(!!(sorting||statusFilter));
  $('folders').ariaPressed=String(!!providerFilter);
  $('filterLabel').textContent=(providerFilter?providerName({provider:providerFilter})+' · ':'')+accountFilters[statusFilter]+(sorting?' ↑':'');
}
$('providerFilters').onclick=e=>{const b=e.target.closest('button');if(!b)return;providerFilter=b.dataset.provider;drawList()};
$('statusFilters').onclick=e=>{const b=e.target.closest('button');if(!b)return;statusFilter=b.dataset.filter;drawList()};
function resetLabel(q){
  const raw=String(q?.weekly_reset||'').trim();
  if(!raw)return '重置待查';
  const en=raw.match(/^([a-z]{3})[a-z]*\.?\s+(\d{1,2})\b/i);
  const mon=en&&'jan feb mar apr may jun jul aug sep oct nov dec'.split(' ').indexOf(en[1].toLowerCase())+1;
  const date=raw.match(/^(?:\d{4}[-/年])?(\d{1,2})[-/月]\s*(\d{1,2})日?$/);
  const short=mon?mon+'月'+Number(en[2])+'日':date?Number(date[1])+'月'+Number(date[2])+'日':raw;
  return short+(/重置|重設/.test(short)?'':'重置');
}
const pctOf=a=>Number.isFinite(a.quota?.weekly_used_pct)?a.quota.weekly_used_pct:null;
function quotaIssue(a){
  const last=a.diagnostics?.findLast(d=>d.action==='额度');
  if(!last||last.at<=(a.quota?.checked_at||0))return '';
  return last.message||'未读取到用量';
}
function usedLabel(a){
  const failed=quotaIssue(a);
  if(pctOf(a)===null)return failed?'查额失败':'用量未查';
  return (failed?'上次已用 ':'已用 ')+pctOf(a)+'%';
}
const bonusLabel=a=>Number.isFinite(a.quota?.extra_used_pct)?'额外已用 '+a.quota.extra_used_pct+'%':'';
const prettyTime=t=>t?new Date(t*1000).toLocaleString('zh-CN',{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false}):'未查询';
function quotaDetails(a){
  const q=a.quota||{};
  const extra=[Number.isFinite(q.extra_used_pct)?'已用 '+q.extra_used_pct+'%':'',q.extra_left,q.extra_expires==='never'?'永不过期':''].filter(Boolean).join(' · ');
  return [[q.plan||'每周额度',usedLabel(a)+' · '+resetLabel(q)],['额外额度',extra||'未读取'],
    ['本机视频','24h '+(a.video_24h_count??0)+' 条'+(Number.isFinite(a.video_7d_count)?' · 7 天 '+a.video_7d_count+' 条':'')],
    ...(a.video_next_slot_at?[['最早移出 24h 统计',prettyTime(a.video_next_slot_at)]]:[]),
    ...(a.video_cooldown_until?[['视频冷却至',prettyTime(a.video_cooldown_until)]]:[]),
    ...(a.hold_until?[['可复核时间',prettyTime(a.hold_until)]]:[]),
    ['查询成功时间',prettyTime(q.checked_at)],
    ...(quotaIssue(a)?[['最近查额失败',quotaIssue(a)]]:[]),['反代状态',state(a)]];
}
function quotaTitle(a){return quotaDetails(a).map(([l,v])=>l+' · '+v).join('\n')}
function meter(a){
  const n=pctOf(a);
  return `<span class="gauge ${n===null?'unknown':n>=95?'critical':n>=80?'high':''}" aria-hidden="true"><span style="width:${Math.max(0,Math.min(100,n||0))}%"></span></span>`;
}
function avatar(a){
  const name=a?.label||'M';
  const tone=(Array.from(name).reduce((n,c)=>n+c.codePointAt(0),0)%6);
  return `<span class="face face-${tone}">${esc(Array.from(name)[0])}<i class="${a?.busy?'warn':a?.available?'ok':a?.enabled?'bad':''}"></i>${providerOf(a)==='muse'?glyph('museIcon'):''}</span>`;
}
function drawList(){
  drawPoolState();renderFilters();
  const q=$('query').value.trim().toLowerCase(),pins=new Set(deskPrefs.pins);
  const rows=accounts.filter(a=>(!providerFilter||providerFilter===providerOf(a))&&
    (!statusFilter||({available:a.available,busy:a.busy,issue:a.enabled&&!a.available,off:!a.enabled,pins:pins.has(a.id)})[statusFilter])&&
    [a.label,a.id,providerName(a),state(a),a.proxy?.server].some(v=>String(v||'').toLowerCase().includes(q)));
  rows.sort((a,b)=>Number(pins.has(b.id))-Number(pins.has(a.id))||(sorting?(pctOf(a)??101)-(pctOf(b)??101):0));
  $('count').textContent=rows.length;
  const html=rows.map(a=>{
    const id=esc(a.id),muse=providerOf(a)==='muse',pin=pins.has(a.id),label=esc(a.label||a.id);
    const desc=checkingIds.has(a.id)?'正在校验…':a.busy?'使用中':!a.available?state(a):a.proxy?'独立代理':pin?'已置顶':state(a);
    const extra=muse?bonusLabel(a):'';
    const line=muse?`<span class="usage-line">${meter(a)}<span>${usedLabel(a)}</span><span class="mini-video" title="近 24 小时本机出片数">${glyph('film')}${a.video_24h_count??0}</span><span>${esc(resetLabel(a.quota))}</span></span>`:`<span class="usage-line">${esc(siteUrlOf(a))}</span>`;
    return `<div class="account-row">
      <button class="person ${selected===a.id?'chosen':''}" data-id="${id}" aria-pressed="${selected===a.id}" title="${label} · ${esc(muse?quotaTitle(a):siteUrlOf(a))}">${avatar(a)}
      <span class="who"><span class="person-name"><b>${label}</b><em>${esc(providerName(a))} · ${tab==='chat'&&muse?'协议':'网页'}</em></span>
      <small>${esc(desc)}${extra?' · '+extra:''}</small>${line}</span></button>
      <span class="row-actions"><button data-pin-account="${id}" title="${pin?'取消置顶':'置顶'}">${pin?'取消置顶':'置顶'}</button><button data-edit="${id}" title="编辑账号">${glyph('editIcon')}</button><button class="danger" data-delete="${id}" title="删除账号">${glyph('trashIcon')}</button></span></div>`;
  }).join('')||(accounts.length?'<div class="empty"><p>没有匹配的账号</p><button id="showEverything">显示全部</button></div>':'<div class="empty"><p>还没有账号</p><button data-click="quickLogin" class="accent">＋ 网页登录</button></div>');
  if($('accounts')._html!==html){$('accounts').innerHTML=html;$('accounts')._html=html}
}
$('accounts').addEventListener('click',e=>{
  if(e.target.id==='showEverything')return $('resetFilter').click();
  const id=e.target.closest('[data-pin-account]')?.dataset.pinAccount;
  if(!id)return;
  deskPrefs.pins=deskPrefs.pins.includes(id)?deskPrefs.pins.filter(v=>v!==id):[id,...deskPrefs.pins];
  drawList();saveDesk();
});
function drawUsageHeader(){
  const a=current(),muse=a&&providerOf(a)==='muse';
  $('usageBadges').hidden=!muse||!['browser','chat'].includes(tab);
  $('currentDot').className=a?.busy?'warn':a?.available?'ok':a?.enabled?'bad':'';
  $('currentDot').title=a?state(a):'';
  if(tab!=='group'){
    $('activate').hidden=!a||a.enabled||waiting(a);
    $('network').disabled=busy||!!(a&&waiting(a));
    $('quota').textContent=a?.review_due?'复核额度':'查额度';
  }
  if($('usageBadges').hidden)return;
  $('subtitle').textContent='Muse';
  $('quota').disabled=busy||!canCheck(a)||probing;
  const count=a.video_24h_count??0;
  const status=!a.available?state(a):a.busy?'使用中':quotaIssue(a)||pctOf(a)===null?'本机视频':'视频可用';
  const video=a.video_cooldown_until?'冷却至 '+prettyTime(a.video_cooldown_until):status+' · 24h '+count+' 条';
  const badges=`<button id="usedBadge" class="${quotaIssue(a)?'stale':''}" title="${esc(quotaTitle(a))}">${usedLabel(a)} · ${esc(resetLabel(a.quota))}</button><button id="videoBadge" class="${!a.available||quotaIssue(a)?'cool':''}" title="${esc(quotaTitle(a))}">${glyph('film')}${esc(video)}</button><button id="proxyBadge" title="设置账号代理">${esc(a.proxy?.server||'默认网络')}</button>`;
  if($('usageBadges')._html===badges&&$('usageBadges')._id===a.id)return;
  $('usageBadges')._id=a.id;
  $('usageBadges').innerHTML=badges;$('usageBadges')._html=badges;
  $('usedBadge').onclick=$('videoBadge').onclick=()=>openUsage(a.id);
  $('proxyBadge').onclick=()=>$('network').click();
}
function paintUsage(){
  const all=museAccounts(),rows=all.filter(a=>!usageId||a.id===usageId);
  $('usageTitle').textContent=usageId?'账号用量':'用量总览';
  $('usageSummary').textContent=`${all.length} 个 Muse 账号 · ${all.filter(a=>a.available).length} 个可用 · 近 24 小时本机出片 ${all.reduce((v,a)=>v+(a.video_24h_count||0),0)} 条`;
  $('usageCards').innerHTML=rows.map(a=>`<article><div class="usage-name">${avatar(a)}<b>${esc(a.label)}</b><button data-probe="${esc(a.id)}" ${canCheck(a)&&!probing?'':'disabled'}>${a.review_due?'复核':'查额度'}</button></div>${meter(a)}<dl>${quotaDetails(a).map(([k,v])=>`<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join('')}</dl></article>`).join('')||'<p>暂无 Muse 账号</p>';
  $('probeUsage').disabled=probing||!rows.some(canCheck);
  $('probeUsage').textContent=probing?'查询中…':usageId?'刷新额度':'刷新可用账号额度';
  $('refreshAll').disabled=probing;
  $('quota').disabled=busy||!canCheck(current())||probing;
}
const canCheck=a=>a&&providerOf(a)==='muse'&&!a.busy&&!checkingIds.has(a.id)&&a.enabled&&a.ok!==false&&!waiting(a)&&(a.available||a.review_due);
function openUsage(id=''){
  usageId=id;paintUsage();$('usageNote').textContent='周用量与重置时间取自最近一次官网查询。视频按本机完成记录统计。';
  if(!$('quotaDlg').open)$('quotaDlg').showModal();
}
async function checkUsage(id){
  if(probing)return;
  const ids=museAccounts().filter(a=>(!id||a.id===id)&&canCheck(a)).map(a=>a.id);
  if(!ids.length){$('usageNote').textContent='没有可查询的空闲账号';return}
  probing=true;paintUsage();
  const failed=[];
  try{
    for(const [i,aid] of ids.entries()){
      $('usageNote').textContent=`查询中 ${i+1}/${ids.length} · ${accountNamed(aid)?.label||''}`;
      try{await api(route(aid)+'/quota',{})}catch(e){failed.push((accountNamed(aid)?.label||aid)+' · '+e.message)}
      await syncAccountData(true);paintUsage();
    }
    $('usageNote').textContent=`已更新 ${ids.length-failed.length}/${ids.length} 个账号`+(failed.length?'。'+failed.join('。'):'');
  }finally{probing=false;paintUsage()}
}
$('quota').onclick=guard(async()=>{openUsage(selected);await checkUsage(selected)});
$('overview').onclick=()=>openUsage();
$('refreshAll').onclick=guard(async()=>{openUsage();await checkUsage('')});
$('probeUsage').onclick=guard(()=>checkUsage(usageId));
$('usageCards').onclick=guard(e=>{const id=e.target.closest('[data-probe]')?.dataset.probe;if(id)return checkUsage(id)});
$('goPool').onclick=()=>{$('quotaDlg').close();$('routing').click()};
// Only update snapshots during active work. Do not rebuild a live page or draft.
let snapshotRequest;
async function syncAccountData(fresh=false){
  if(!server)return;
  if(fresh&&snapshotRequest)await snapshotRequest.catch(()=>{});
  if(snapshotRequest)return snapshotRequest;
  const before=accounts;
  snapshotRequest=Promise.all([api('/admin/accounts'),api('/admin/settings')]).then(([data,s])=>{
    if(before!==accounts)return;
    accounts=data.accounts;autoRoute=s.auto_switch!==false;fixedAccount=s.current_account_id||'';
    $('dot').className='ok';drawList();drawUsageHeader();
    if($('quotaDlg').open&&!probing)paintUsage();
    if(tab==='group'&&room&&!room.running){
      const ids=museAccounts().filter(a=>a.available).slice(0,50).map(a=>a.id);
      if(room.auto_switch&&ids.join()!==room.members.join()){room.members=ids;roomHeader()}
      else drawMembers();
    }
  }).finally(()=>{snapshotRequest=null});
  return snapshotRequest;
}
setInterval(()=>{if(!document.hidden&&!probing&&!busy&&server)syncAccountData().catch(()=>{$('dot').className='warn'})},15000);
document.addEventListener('click',e=>{if(e.target.closest('[data-dismiss]'))e.target.closest('dialog').close()});
function commands(){
  const q=$('findAction').value.trim().toLowerCase();
  const items=[['添加账号','add'],['导入 Cookie','importCookie'],['导出账号','exportAccounts'],['用量总览','overview'],['反代调度','routing'],['代理池','proxyLink'],['反代 API','endpoint'],['管理台','manage'],['设置','openSettings']];
  const list=[...items.map(([text,id])=>[text,()=>$(id).click()]),...['light','dark','system'].map((key,n)=>['主题 · '+['浅色','深色','跟随系统'][n],()=>$('themes').children[n].click()]),...accounts.map(a=>['账号 · '+a.label,()=>change('browser',a.id)]),...groups.map(g=>['群聊 · '+g.name,()=>selectRoom(g.id)])];
  const buttons=list.filter(([name])=>name.toLowerCase().includes(q)).map(([name,fn])=>{
    const b=document.createElement('button');b.textContent=name;b.onclick=guard(()=>{$('palette').close();return fn()});return b;
  });
  $('commands').replaceChildren(...buttons);
  if(!buttons.length)$('commands').textContent='未找到匹配的功能、账号或群聊';
}
$('command').onclick=()=>{$('findAction').value='';commands();$('palette').showModal();$('findAction').focus()};
$('findAction').oninput=commands;
$('findAction').onkeydown=e=>{if(e.key==='Enter'&&!e.isComposing)$('commands').firstElementChild?.click()};
document.addEventListener('keydown',e=>{
  if((e.metaKey||e.ctrlKey)&&e.key.toLowerCase()==='k'&&!document.querySelector('dialog[open]')){e.preventDefault();$('command').click()}
  if(e.key==='Escape')hideSideMenus();
});

$('returnMain').onclick=()=>setBrowse(false);
