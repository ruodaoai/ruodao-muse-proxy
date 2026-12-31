// Run the desktop isolated-web regression against a disposable local marketplace.
// Current shells require entering the anonymous workspace before the sidebar appears.
import { mkdtempSync, mkdirSync, readFileSync, writeFileSync, rmSync } from 'node:fs';
import { pathToFileURL, fileURLToPath } from 'node:url';
import { join } from 'node:path';
import { tmpdir } from 'node:os';

const desktop=fileURLToPath(new URL('../../product/ruodao-desktop/',import.meta.url));
const script=join(desktop,'scripts/e2e/verify-muse-isolated-web.mjs');
const fixture=mkdtempSync(join(tmpdir(),'muse-e2e-seed-'));
mkdirSync(join(fixture,'codex-home'),{recursive:true});
writeFileSync(join(fixture,'codex-home/config.toml'),
  `[marketplaces.codex-market]\nsource_type = "local"\nsource = "${fixture.replaceAll('\\','/')}/codex-home/plugins/codex-market"\n`);
process.env.CODEX_HARNESS_REAL_USER_DATA=fixture;
process.env.CODEX_HARNESS_KEEP_SECRETS='0';
process.env.CODEX_HARNESS_API_KEY='e2e-key';
delete process.env.VITE_DEV_SERVER_URL;
const source=readFileSync(script,'utf8')
  .replace('"./lib/harness.mjs"',JSON.stringify(pathToFileURL(join(desktop,'scripts/e2e/lib/harness.mjs')).href))
  .replace('fileURLToPath(import.meta.url)',JSON.stringify(script))
  // Electron registers a navigation target before its document has been parsed.
  .replace('  const guestTitle = await evalGuest(', [
    '  await waitGuest(`${WEB}/app`, `document.readyState === "complete" && !!document.getElementById("title")`, true);',
    '  const guestTitle = await evalGuest('
  ].join('\n'))
  .replace('  await sleep(2500);',`  await sleep(2500);
  await harness.waitFor(\\u0060document.body.innerText.includes("匿名进入") || !!document.querySelector(".app-shell")\\u0060,{timeoutMs:30000,label:"工作区登录页"});
  if(await harness.eval(\\u0060document.body.innerText.includes("匿名进入")\\u0060)) await harness.clickByText("匿名进入",{exact:true});
  await sleep(1200);
  console.log(await harness.eval('document.body.innerText.slice(0,180)'));
  `.replaceAll("\\u0060",String.fromCharCode(96)))
  .replace('site_url: `${WEB}/app`, profile_dir:', 'quota: {weekly_used_pct: 14,weekly_reset:"Jan 6"},video_24h_count:2,site_url: `${WEB}/app`, profile_dir:')
  .replace('  const isoLayout = await frame(', `  await frame('document.querySelector("#usedBadge").click()');
  await waitFrame('document.querySelector("#quotaDlg").open',"用量弹窗");
  harness.check("用量与重置日期、视频统计",await frame('document.querySelector("#usageCards").innerText.includes("已用 14% · 1月6日重置") && document.querySelector("#usageCards").innerText.includes("24h 2 条")'));
  await frame('document.querySelector("#quotaDlg [data-dismiss]").click()');
  const isoLayout = await frame(`)
  // The harness serves HTTP on loopback. Register it as a fixture-only provider
  // so user-configured custom sites still have to use HTTPS.
  .replace('p.value = "custom"; p.dispatchEvent(new Event("change"));', '')
  .replace('document.getElementById("label").value = "网页登录号";', `
    PROVIDERS["custom-fixture"] = {name:"测试站点",url:document.getElementById("loginSiteUrl").value};
    p.add(new Option("测试站点","custom-fixture"));p.value="custom-fixture";p.dispatchEvent(new Event("change"));
    document.getElementById("label").value = "网页登录号";`)
  .replace('  const result = harness.summary(', `  await frame('change("group")');
  await waitFrame('document.querySelector("#groupBar")?.hidden===false',"群聊入口");
  await frame('document.querySelector("#newGroup").click()');
  harness.check("群聊编辑器和四种模式",await frame('document.querySelector("#roomDlg")?.open && document.querySelectorAll("#roomModes [data-mode]").length===4'));
  const result = harness.summary(`);
try {
  await import('data:text/javascript;base64,'+Buffer.from(source).toString('base64'));
} catch(error) {
  console.error(error.message);process.exitCode=1;
} finally {
  rmSync(fixture,{recursive:true,force:true});
}
