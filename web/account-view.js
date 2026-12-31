// 两个管理台共用相同的本地账号视图。打开诊断不向 Muse 发送请求。
function accountState(a) {
  if (a.review_due && a.ok === false) return '请先更新登录';
  if (a.hold_until) return a.review_due ? '待复核额度' : '本周暂停';
  if (a.video_cooldown_left > 0) return '冷却中';
  if (a.ok === false) return '登录失效';
  if (!a.enabled) return '未启用';
  return a.ok ? (a.current && !a.auto_switch ? '固定账号' : '可用') : '已启用 · 未验证';
}
function accountRow(a, i) {
  const wait = a.hold_until && !a.review_due || a.video_cooldown_left > 0;
  const last = a.diagnostics?.at(-1);
  const review = a.review_due && a.enabled && a.ok !== false && !wait;
  return `<tr>
    <td><b>${esc(a.label)}</b><div class="mono">${esc(a.id)}</div>
      <button class="ghost mini" onclick="showDiagnostics(${i})">查看诊断 · ${a.diagnostics?.length || 0}</button></td>
    <td><span class="badge ${a.available ? 'ok' : a.enabled || wait ? 'warn' : 'mute'}">${accountState(a)}</span>
      <div class="hint">${wait ? '复核时间 ' + fmtTime(a.hold_until || a.video_cooldown_until) : esc(last?.message || '暂无诊断记录')}</div></td>
    <td>${quotaBadge(a)}<div>${expiryBadge(a)}</div></td>
    <td><div class="acts">
      <button class="ghost mini" data-action="select" ${!a.enabled && wait ? 'disabled' : ''}>${a.enabled ? '停用' : '启用'}</button>
      <button class="ghost mini" data-action="check" ${a.available ? '' : 'disabled'}>测试</button>
      <button class="ghost mini" data-action="quota" ${a.available || review ? '' : 'disabled'}>${review ? '复核额度' : '额度'}</button>
      <button class="ghost mini" data-action="proxy" ${wait ? 'disabled' : ''}>代理</button>
      <button class="ghost mini" data-action="rename">改名</button>
      <button class="ghost mini" data-action="cookies" ${wait ? 'disabled' : ''}>更新 Cookie</button>
      <button class="danger mini" data-action="delete">删除</button>
    </div></td></tr>`;
}
function showDiagnostics(index) {
  const a = accounts[index];
  const dialog = document.createElement('dialog');
  dialog.className = 'proxy-dialog';
  dialog.style.cssText = 'width:min(540px,92vw);max-height:82vh;overflow:auto;overflow-wrap:anywhere';
  dialog.setAttribute('aria-labelledby', 'diagnosisTitle');
  dialog.innerHTML = `<form method="dialog"><button class="ghost mini" style="float:right">关闭</button></form>
    <h3 id="diagnosisTitle">${esc(a.label)} · ${accountState(a)}</h3>
    <p class="hint">上次使用 ${ago(a.last_used)} · ${a.cookie_count} 项 Cookie · ${esc(a.proxy?.server || '默认网络')}</p>
    ${a.hold_until ? `<p>${a.review_due ? '请手动复核额度，确认有余量后才能使用。' : '暂停登录检测、额度查询和生成。最早复核时间 ' + fmtTime(a.hold_until)}</p>` : ''}
    <p class="hint">最近 30 条本地诊断，按时间倒序。仅显示状态码和分类摘要。</p>
    ${(a.diagnostics || []).slice().reverse().map(e => `<div style="border-top:1px solid var(--line);padding:12px 0">
      <div class="mono">${fmtTime(e.at)} · ${esc(e.action)} ${e.status ? ' · HTTP ' + esc(e.status) : ''}</div>
      <div>${esc(e.message)}</div></div>`).join('') || '<p>暂无诊断记录</p>'}`;
  document.body.appendChild(dialog);
  dialog.addEventListener('close', () => dialog.remove(), {once:true});
  dialog.showModal();
}
document.addEventListener('DOMContentLoaded', () => {
  $('poolBody').addEventListener('click', e => {
    const b = e.target.closest('button[data-action]');
    if (!b || b.disabled) return;
    const a = accounts[b.closest('tr').sectionRowIndex];
    switch (b.dataset.action) {
      case 'select': return toggleAcc(a.id, !a.enabled);
      case 'check': return testAcc(a.id);
      case 'quota': return queryQuota(a.id, b);
      case 'proxy': return openProxy(a.id);
      case 'rename': return renameAcc(a.id, a.label);
      case 'cookies': return updateCookies(a.id);
      case 'delete': return delAcc(a.id, a.label);
    }
  });
});
