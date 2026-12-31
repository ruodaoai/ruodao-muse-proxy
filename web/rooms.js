// Loaded after studio.js. Account selection in the browser never changes API routing.
const museAccounts=()=>accounts.filter(a=>providerOf(a)==='muse');
const accountNamed=id=>accounts.find(a=>a.id===id);
let poolChoice=true, pinChoice='';
function drawPoolState(){
  const pool=museAccounts();
  $('routing').classList.toggle('fixed',!autoRoute);
  $('poolState').textContent=!routingSupported?'设置':autoRoute?
    `自动切换 · ${pool.filter(a=>a.available).length}/${pool.length}`:
    '固定 · '+(accountNamed(fixedAccount)?.label||'待选择');
}
function poolPreview(){
  $('poolAuto').ariaPressed=String(poolChoice);
  $('poolFixed').ariaPressed=String(!poolChoice);
  $('poolHint').textContent=poolChoice?'新请求优先选最久未用的空闲账号。会话失效或额度不足时换号，已返回内容的请求不会重发。':'选一个账号处理新请求。账号不可用时暂停，不自动换号。';
  $('poolList').innerHTML=museAccounts().map(a=>`<button data-pin="${esc(a.id)}" aria-pressed="${!poolChoice&&a.id===pinChoice}" ${!a.available?'disabled':''}><span>${esc(a.label)}</span><small>${esc(a.busy?'使用中':a.available?(poolChoice?'可用':a.id===pinChoice?'已选择':'可选'):state(a))} · ${usedLabel(a)} · ${esc(resetLabel(a.quota))}</small></button>`).join('')||'<p>请先导入 Muse 账号</p>';
  $('enableAll').hidden=!museAccounts().some(a=>!a.enabled&&!waiting(a)&&!a.review_due&&a.ok!==false);
  $('savePool').disabled=!poolChoice&&!museAccounts().some(a=>a.id===pinChoice&&a.available);
}
$('routing').onclick=$('apiPool').onclick=guard(async()=>{
  if(!routingSupported)return notify('请在设置中重启 Muse 反代服务以加载新功能');
  await syncAccountData(true);
  poolChoice=autoRoute;pinChoice=fixedAccount||selected;
  $('poolError').textContent='';poolPreview();$('poolDlg').showModal();
});
$('poolAuto').onclick=()=>{poolChoice=true;poolPreview()};
$('poolFixed').onclick=()=>{poolChoice=false;poolPreview()};
$('poolList').onclick=e=>{
  const b=e.target.closest('[data-pin]');if(!b)return;
  pinChoice=b.dataset.pin;poolChoice=false;poolPreview();
};
$('closePool').onclick=()=>$('poolDlg').close();
async function savePool(enable){
  $('savePool').disabled=$('enableAll').disabled=true;
  try{
    if(enable)await api('/admin/pool/enable',{});
    else await api('/admin/settings',{auto_switch:poolChoice,current_account_id:poolChoice?'':pinChoice},'PUT');
    $('poolDlg').close();await syncAccountData(true);
    $('apiPool').textContent=$('routing').textContent;
    notify(enable?'已启用可用账号并开启自动切换':'已保存调度方式');
  }catch(e){$('poolError').textContent=e.message}
  finally{$('enableAll').disabled=false;poolPreview()}
}
$('savePool').onclick=()=>savePool(false);
$('enableAll').onclick=()=>savePool(true);

const modes={
  parallel:['并行讨论','成员同时独立回答，适合对比不同思路。'],
  review:['评审流','第一位成员起草，其他成员并行评审，主笔根据反馈定稿。'],
  relay:['A2A 接力','成员按顺序接收上一棒的回复，逐步完善结果。'],
  commander:['指挥官派活','第一位成员分配任务，指定成员并行执行，再由指挥官汇总。']
};
const stageNames={running:'回复中',queued:'等待中',completed:'完成',failed:'失败',empty:'无回复',stopped:'已停止',interrupted:'已中断',partial:'部分失败'};
const drafts=new Map(),roomPicks=new Map(),inFlight=new Set();
let roomTimer, room=null, editId='', editMode='parallel', targets=new Set();
function draftKey(t,a,g){return t==='group'?'group:'+g:t+':'+a}
function switchDraft(next,id,gid){
  drafts.set(draftKey(tab,selected,groupId),$('text').value);
  $('text').value=drafts.get(draftKey(next,id,gid))||'';
  if(tab==='group'&&groupId)roomPicks.set(groupId,targets);
  targets=next==='group'&&roomPicks.has(gid)?roomPicks.get(gid):new Set();
}
function modeButtons(active,disabled=false){
  return Object.entries(modes).map(([id,[name,description]])=>`<button type="button" title="${description}" data-mode="${id}" aria-pressed="${active===id}" ${disabled?'disabled':''}>${name}</button>`).join('');
}
function drawRoster(){
  for(const row of $('roomRoster').children){
    const box=row.querySelector('[type=checkbox]');
    box.disabled=$('groupAuto').checked;
    row.querySelector('button').disabled=box.disabled||row===$('roomRoster').firstElementChild;
    row.querySelector('[type=text]').disabled=box.disabled?!accountNamed(row.dataset.member)?.available:!box.checked;
  }
}
function openRoomEditor(group){
  editId=group?.id||'';editMode=group?.mode||'parallel';
  $('roomTitle').textContent=editId?'群聊设置':'新建群聊';
  $('deleteRoom').hidden=!editId;$('deleteRoom').textContent='删除群聊';
  $('roomError').textContent='';
  $('roomName').value=group?.name||'Muse 讨论组';
  $('roomModes').innerHTML=modeButtons(editMode);$('modeHint').textContent=modes[editMode][1];
  $('groupAuto').checked=group?.auto_switch!==false;
  const ids=group?.members||museAccounts().filter(a=>a.available).map(a=>a.id);
  const ordered=[...new Set([...ids,...museAccounts().map(a=>a.id)])].map(accountNamed).filter(Boolean);
  $('roomRoster').innerHTML=ordered.map(a=>`<div data-member="${esc(a.id)}"><label title="${esc(a.label)} · ${state(a)}"><input type="checkbox" ${ids.includes(a.id)?'checked':''}><span>${esc(a.label)}</span></label><input type="text" aria-label="${esc(a.label)} 的职责" placeholder="职责（可选）" value="${esc(group?.roles?.[a.id])}" maxlength="240"><button type="button" title="上移一位">↑</button></div>`).join('');
  drawRoster();$('roomDlg').showModal();$('roomName').select();
}
function createGroup(){openRoomEditor(null)}
$('newGroup').onclick=createGroup;
$('editGroup').onclick=()=>room&&openRoomEditor(room);
$('closeRoom').onclick=()=>$('roomDlg').close();
$('groupAuto').onchange=$('roomRoster').onchange=drawRoster;
$('roomRoster').onclick=e=>{
  const row=e.target.closest('button')?.parentElement;
  if(row?.previousElementSibling){row.previousElementSibling.before(row);drawRoster()}
};
$('roomModes').onclick=e=>{
  if(!e.target.dataset.mode)return;
  editMode=e.target.dataset.mode;$('roomModes').innerHTML=modeButtons(editMode);
  $('modeHint').textContent=modes[editMode][1];
};
async function enterRoom(id){
  if(tab!=='group'||groupId!==id)switchDraft('group',selected,id);
  groupId=id;tab='group';document.body.classList.remove('browse');await load();
}
$('roomForm').onsubmit=async e=>{
  e.preventDefault();
  const members=[],roles={};
  for(const row of $('roomRoster').children){
    const id=row.dataset.member;
    if(row.querySelector('[type=checkbox]').checked)members.push(id);
    const role=row.querySelector('[type=text]').value.trim();
    if(role)roles[id]=role;
  }
  const payload={name:$('roomName').value,mode:editMode,auto_switch:$('groupAuto').checked,members,roles};
  $('saveRoom').disabled=true;
  try{
    const saved=await api(editId?groupRoute(editId):'/admin/groups',payload,editId?'PATCH':'POST');
    $('roomDlg').close();await enterRoom(saved.id);
  }catch(e){$('roomError').textContent=e.message}
  finally{$('saveRoom').disabled=false}
};
$('deleteRoom').onclick=guard(async()=>{
  if($('deleteRoom').textContent==='删除群聊'){$('deleteRoom').textContent='确认删除全部记录';return}
  await api(groupRoute(editId),null,'DELETE');$('roomDlg').close();await enterRoom('');
  drafts.delete('group:'+editId);roomPicks.delete(editId);
  targets=roomPicks.get(groupId)||new Set();
  $('text').value=drafts.get('group:'+groupId)||'';
  if(room)roomHeader();
});
function drawRoomList(){
  const query=$('findRoom').value.trim().toLowerCase();
  $('groupCount').textContent=groups.length;
  const found=groups.filter(g=>[g.name,g.preview,...g.members.map(id=>accountNamed(id)?.label)].some(v=>(v||'').toLowerCase().includes(query)));
  $('roomList').innerHTML=found.map(g=>{
    const faces=g.members.slice(0,3).map(id=>avatar(accountNamed(id))).join('');
    const preview=g.running?'讨论中…':g.preview||`${g.members.length} 位成员 · ${modes[g.mode][0]}`;
    return `<button class="group-item" data-room="${esc(g.id)}" aria-pressed="${g.id===groupId}">
      <span class="faces">${faces||glyph('people')}</span><span class="who"><span class="person-name"><b>${esc(g.name)}</b><em>${g.members.length} 人</em></span>
      <small>${esc(preview)}</small></span></button>`;
  }).join('')||`<p>${query?'未找到匹配群聊':'创建群聊后可在这里切换讨论组'}</p>`;
}
$('findRoom').oninput=drawRoomList;
async function selectRoom(gid){
  if(busy)return;
  if(gid!==groupId||tab!=='group')switchDraft('group',selected,gid);
  groupId=gid;tab='group';document.body.classList.remove('browse');await render();
}
$('roomList').onclick=guard(e=>{
  const b=e.target.closest('[data-room]');if(b)return selectRoom(b.dataset.room);
});
function syncRoomPreview(){
  const last=room.messages.at(-1);
  const reply=last?.results.findLast(r=>r.status==='completed'&&r.content);
  const g=groups.find(g=>g.id===groupId);
  if(!g)return;
  Object.assign(g,{running:room.running,mode:room.mode,members:room.members,
    preview:(reply?reply.label+' · '+reply.content:last?.content||'').slice(0,100)});
  drawRoomList();
}
function drawMembers(){
  $('memberBar').hidden=false;
  $('memberBar').innerHTML=room.members.map(id=>{
    const a=accountNamed(id);
    return `<button type="button" data-inspect="${esc(id)}" title="${esc(a?quotaTitle(a):'已移除')}" ${a?'':'disabled'}>${glyph('museIcon')}<i class="${a?.busy?'warn':a?.available?'ok':''}"></i>${esc(a?.label||'已移除')}${room.roles?.[id]?`<small>${esc(room.roles[id])}</small>`:''}</button>`;
  }).join('')||'<small>没有可用的群成员，请检查反代调度或编辑成员。</small>';
}
$('memberBar').onclick=e=>{const b=e.target.closest('[data-inspect]');if(b)openUsage(b.dataset.inspect)};
function contextCount(){$('contextCount').textContent=$('contextText').value.length+' / 8000'}
$('contextText').oninput=contextCount;
function editContext(append=''){
  if(!room)return;
  const next=[room.shared_context,append].filter(Boolean).join('\n\n');
  if(next.length>8000)return notify('合并后超过 8000 字，请先精简共享上下文');
  $('contextText').value=next;contextCount();$('contextDlg').showModal();
}
$('sharedContext').onclick=()=>editContext();
$('saveConclusion').onclick=()=>{
  const last=room.messages.at(-1);
  const results=last?.results.filter(r=>r.status==='completed'&&r.content)||[];
  const summary=results.filter(r=>['定稿','汇总'].includes(r.stage));
  if(!results.length)return notify('本轮没有可保存的文字回复');
  editContext((summary.length?summary:results).map(r=>r.label+'：'+r.content).join('\n'));
};
$('contextForm').onsubmit=guard(async e=>{
  e.preventDefault();
  const next=await api(groupRoute(groupId),{shared_context:$('contextText').value.trim()},'PATCH');
  if(next.shared_context===undefined)throw Error('请先重启本机反代服务再保存');
  $('contextDlg').close();room=next;roomHeader();
});
$('clearRoom').onclick=()=>$('eraseDlg').showModal();
$('eraseNow').onclick=guard(async()=>{
  room=await api(groupRoute(groupId)+'/messages',null,'DELETE');
  $('eraseDlg').close();roomHeader();showTurns();
});
$('relayOptions').onclick=guard(async e=>{
  const gid=groupId,btn=e.target.closest('[data-hops]');if(!btn)return;
  const next=await api(groupRoute(gid),{relay_limit:Number(btn.dataset.hops)},'PATCH');
  if(tab==='group'&&groupId===gid){room=next;roomHeader()}
});
let atIndex=0,atStart=0,atItems=[];
function showMentions(){
  const el=$('text'),match=el.value.slice(0,el.selectionStart).match(/(?:^|\s)@([^\s@]*)$/);
  $('atMenu').hidden=true;
  if(tab!=='group'||!room||!match||el.selectionStart!==el.selectionEnd)return;
  atStart=el.selectionStart-match[1].length-1;
  atItems=[['','Muse','自动选一位'],...room.members.map(id=>[id,accountNamed(id)?.label,room.roles?.[id]||''])].filter(([,name])=>name&&name.toLowerCase().includes(match[1].toLowerCase()));
  if(!atItems.length)return;
  atIndex=0;$('atMenu').hidden=false;
  $('atMenu').innerHTML=atItems.map(([,name,desc],i)=>`<button type="button" data-at="${i}" aria-selected="${!i}">@${esc(name)} <small>${esc(desc)}</small></button>`).join('');
}
function acceptMention(index){
  const [id]=atItems[index],el=$('text');
  if(id)targets.add(id);else targets.clear();
  el.setRangeText(id?'':'@Muse ',atStart,el.selectionStart,'end');
  $('atMenu').hidden=true;roomHeader();el.focus();
}
$('text').addEventListener('input',showMentions);
$('atMenu').onclick=e=>{const b=e.target.closest('[data-at]');if(b)acceptMention(Number(b.dataset.at))};
document.addEventListener('pointerdown',e=>{if(!e.target.closest('#atMenu'))$('atMenu').hidden=true});
function handleMentionKey(e){
  if($('atMenu').hidden)return false;
  if(!['Enter','Escape','ArrowDown','ArrowUp','Tab'].includes(e.key))return false;
  e.preventDefault();
  if(e.key==='Escape')$('atMenu').hidden=true;
  else if(e.key==='Enter'||e.key==='Tab')acceptMention(atIndex);
  else{
    atIndex=(atIndex+(e.key==='ArrowDown'?1:-1)+atItems.length)%atItems.length;
    Array.from($('atMenu').children).forEach((el,i)=>el.setAttribute('aria-selected',String(atIndex===i)));
    $('atMenu').children[atIndex].scrollIntoView({block:'nearest'});
  }
  return true;
}
$('modeBar').onclick=guard(async e=>{
  const mode=e.target.dataset.mode,gid=groupId;
  if(!mode||!room||mode===room.mode)return;
  const next=await api(groupRoute(gid),{mode},'PATCH');
  if(tab==='group'&&groupId===gid){room=next;roomHeader();if(!room.messages.length)showTurns()}
});
$('newTopic').onclick=guard(async()=>{
  if(!room)return;
  const gid=groupId;await api(groupRoute(gid)+'/topic',{});
  if(tab==='group'&&groupId===gid){await render();notify('已开始新话题，之前的讨论不带入新消息')}
});
$('exportRoom').onclick=()=>{
  if(!room)return;
  const body=room.messages.map(m=>['## 我\n\n'+m.content,...m.results.map(r=>`### ${r.label} · ${r.stage||'回复'}\n\n${r.content||r.error||''}`)].join('\n\n')).join('\n\n');
  const link=document.createElement('a');
  link.href=URL.createObjectURL(new Blob(['# '+room.name+'\n\n'+body],{type:'text/markdown;charset=utf-8'}));
  link.download=room.name+'.md';link.click();setTimeout(()=>URL.revokeObjectURL(link.href),3000);
};
function roomHeader(){
  const running=room.running||inFlight.has(groupId);
  $('title').textContent=room.name;
  $('subtitle').textContent=`${room.members.length} 位成员 · ${room.auto_switch?'自动加入':'固定成员'} · ${running?'讨论中':modes[room.mode][0]}`;
  $('modeBar').innerHTML=modeButtons(room.mode,running);
  $('relayOptions').hidden=room.mode!=='relay';
  $('relayOptions').innerHTML='接力上限 '+[0,1,2,3].map(n=>`<button type="button" data-hops="${n}" aria-pressed="${(room.relay_limit||0)===n}" ${running?'disabled':''}>${n?n+' 跳':'全部'}</button>`).join('');
  $('composeExplain').textContent=modes[room.mode][1];
  $('sharedContext').textContent='共享上下文'+(room.shared_context?' · 已启用':'');
  for(const key of ['saveConclusion','sharedContext','clearRoom'])$(key).disabled=running||(key!=='sharedContext'&&!room.messages.length);
  drawMembers();syncRoomPreview();
  $('modeBar').title=modes[room.mode][1];
  $('mentions').hidden=false;
  const missing=[...targets].some(id=>!room.members.includes(id));
  $('mentions').innerHTML=[[null,'全体成员'],...room.members.map(id=>[id,accountNamed(id)?.label||'已移除'])].map(([id,label])=>`<button type="button" data-target="${esc(id)}" aria-pressed="${id?targets.has(id):targets.size===0}" title="${esc(room.roles?.[id]||label)}">${id?'@':''}${esc(label)}</button>`).join('');
  $('editGroup').disabled=$('newTopic').disabled=running;
  $('send').disabled=running||missing||!room.members.length;
  $('hint').textContent=missing?'收件人已变更，请重新选择或点全群':'Enter 发送 · Shift + Enter 换行';
  $('stopGroup').hidden=!room.running;
  $('send').textContent=running?'讨论中…':missing?'重新选人':targets.size?'发送给 '+targets.size+' 人':room.members.length?'发送 ↵':'暂无成员';
  $('text').placeholder='输入消息，输入 @ 选择成员，Enter 发送，Shift+Enter 换行';
}
$('mentions').onclick=e=>{
  const id=e.target.dataset.target;if(id===undefined)return;
  if(!id)targets.clear();else if(targets.has(id))targets.delete(id);else targets.add(id);
  roomHeader();$('text').focus();
};
function turnHtml(turn){
  const time=t=>new Date(t*1000).toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit',hour12:false});
  const results=turn.results.map((r,i)=>`<div class="room-reply" data-state="${esc(r.status)}">
    <span class="room-avatar" style="--tone:${(i*61+214)%360}">${esc(Array.from(r.label||'M')[0])}</span>
    <div><div class="reply-meta"><b>${esc(r.label||r.account_id)}</b><span>Muse</span>${r.role?`<span class="role">${esc(r.role)}</span>`:''}<small>${esc(r.stage||'回复')} · ${r.finished_at&&r.status==='completed'?time(r.finished_at):stageNames[r.status]||''}</small>
    ${r.status==='completed'&&r.content?`<button data-savecontext="${esc(r.id)}">沉淀</button>`:''}
    ${r.content?'<button data-copyreply="'+esc(r.id||'')+'">复制</button>':''}
    ${!room.running&&r.status!=='completed'&&r.prompt?'<button data-again="'+esc(r.id)+'">重试</button>':''}</div>
    <div class="reply-body">${esc(r.content)}${renderMedia(r)}${r.error?'<div class="room-error">'+esc(r.error)+'</div>':''}</div></div></div>`).join('');
  return `<div class="room-ask" title="${stamp(turn.at)}">${turn.targets?.length<room.members.length?turn.targets.map(id=>`<b>@${esc(turn.results.find(r=>r.account_id===id)?.label||accountNamed(id)?.label||'成员')}</b> `).join(''):''}${esc(turn.content)}<small>${time(turn.at)} · ${esc(modes[turn.mode]?.[0]||'群聊')} · ${stageNames[turn.status]||'已结束'}</small></div>${results}${turn.error?'<p class="room-error">'+esc(turn.error)+'</p>':''}`;
}
function showTurns(){
  const view=$('view');
  if(!room.messages.length){
    empty('开始讨论',modes[room.mode][1]+' 可点击下方成员单独提问。');return;
  }
  view.innerHTML=room.messages.map(m=>`<article class="room-turn">${turnHtml(m)}</article>`).join('');
  if(room.topic&&room.topic!==room.messages.at(-1)?.topic)view.insertAdjacentHTML('beforeend','<p class="turn-timing">新话题 · 从这里开始</p>');
  view.scrollTop=view.scrollHeight;
}
$('view').addEventListener('click',guard(async e=>{
  if(tab!=='group')return;
  const b=e.target.closest('button');if(!b)return;
  if(b.dataset.savecontext){
    const r=room.messages.flatMap(m=>m.results).find(r=>r.id===b.dataset.savecontext);
    if(r)editContext(r.label+'：'+r.content);
    return;
  }
  if(b.dataset.again)return sendGroup('',b.dataset.again);
  if(b.dataset.copyreply!==undefined){
    const content=room?.messages.flatMap(m=>m.results).find(r=>r.id===b.dataset.copyreply)?.content;
    if(!content)return;
    await host.clipboard.writeText(content);notify('已复制回复');
  }
}));
async function renderGroup(n){
  $('hint').textContent='Enter 发送 · Shift + Enter 换行';
  room=null;$('title').textContent='群聊';$('subtitle').textContent='多账号协作';
  for(const key of ['modes','account','activate','network','quota','composer','threadBar'])$(key).hidden=true;
  $('groupBar').hidden=false;$('modeBar').replaceChildren();$('groupBar').querySelector('.room-tools').hidden=!groupId;

  if(!groupId){
    empty('还没有群聊','选择多个 Muse 账号，一起讨论、评审或接力完成任务。','<button data-click="newGroup" class="accent">＋ 新建群聊</button>');return;
  }
  let detail;
  try{detail=await api(groupRoute(groupId))}catch(e){
    if(n===epoch)empty('群聊暂不可用',e.message,'<button data-click="settings">服务设置</button>');
    return;
  }
  if(n!==epoch)return;
  room=detail;$('composer').hidden=false;$('composer').classList.add('group-composer');
  $('reset').hidden=$('options').hidden=true;
  roomHeader();showTurns();
  if(room.running)pollRoom(n);
}
function pollRoom(n){
  clearTimeout(roomTimer);
  roomTimer=setTimeout(async()=>{
    if(n!==epoch||!room)return;
    try{
      const data=await api(groupRoute(groupId)+'?live=true');
      if(n!==epoch||!room)return;
      const view=$('view'), last=view.querySelector('article.room-turn:last-of-type');
      const follow=view.scrollHeight-view.clientHeight-view.scrollTop<65;
      if(last&&data.message&&data.message.id===room.messages.at(-1)?.id){
        room.messages[room.messages.length-1]=data.message;room.running=data.running;
        const html=turnHtml(data.message);
        if(html!==last._content){last.innerHTML=html;last._content=html}
        if(follow)view.scrollTop=view.scrollHeight;
      }else return render();
      if(!data.running){
        roomHeader();
        const roster=await api('/admin/accounts');
        if(n===epoch){accounts=roster.accounts;drawList();drawMembers()}
        return;
      }
    }catch(e){if(n===epoch)notify(e.message)}
    if(n===epoch)pollRoom(n);
  },450);
}
async function sendGroup(text,retry){
  const gid=groupId;if(!room||room.running||inFlight.has(gid))return;
  if(!retry&&[...targets].some(id=>!room.members.includes(id)))return notify('收件人已变更，请重新选择或点全群');
  const key=draftKey(tab,selected,gid),previous=room, input=$('text').value;
  inFlight.add(gid);roomHeader();
  try{
    const result=await api(groupRoute(gid)+'/chat',{text,background:true,targets:[...targets],retry});
    if(!retry&&drafts.get(key)===input){drafts.delete(key);roomPicks.delete(gid)}
    if(tab!=='group'||groupId!==gid)return;
    if(!retry&&$('text').value===input){$('text').value='';$('atMenu').hidden=true;targets.clear()}
    inFlight.delete(gid);
    if(room!==previous||!result.message)return await render();
    // Keep older messages and their media in place. Only the new turn needs to change.
    const view=$('view');
    if(!room.messages.length)view.replaceChildren();
    view.querySelector(':scope > .turn-timing')?.remove();
    room.messages.push(result.message);
    if(room.messages.length>100){room.messages.shift();view.querySelector('.room-turn')?.remove()}
    room.running=result.running;
    view.insertAdjacentHTML('beforeend',`<article class="room-turn">${turnHtml(result.message)}</article>`);
    view.scrollTop=view.scrollHeight;
    $('text').focus();
    if(room.running)pollRoom(epoch);
  }finally{
    inFlight.delete(gid);
    if(tab==='group'&&gid===groupId&&room)roomHeader();
  }
}
$('stopGroup').onclick=guard(async()=>{
  await api(groupRoute(groupId)+'/stop',{});notify('已请求停止，不再派发后续任务');
});
boot().catch(e=>{empty('暂时无法打开工作台',e.message,'<button data-click="settings" class="accent">打开服务设置</button>');$('service').textContent='连接失败'});
