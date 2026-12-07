/* Run after the owned A server has been stopped/recreated and B disabled. */
const fs=require('node:fs/promises');const path=require('node:path');const {chromium}=require('playwright');
(async()=>{
 const root=path.resolve('verification/phase6/evidence/research');const before=JSON.parse(await fs.readFile(path.join(root,'browser-acceptance.json'),'utf8'));
 if(before.status!=='PASS')throw Error('Successful owned research fixtures required');
 const access=JSON.parse(await fs.readFile(process.env.CBLIP_RESEARCH_ACCESS,'utf8'));
 const report={status:'FAIL',checks:[],scope:'Real recreation/login and revoked-cookie check with development accounts; files persist, Python memory recovery is not claimed.'};
 const b=await chromium.launch({executablePath:'C:/Program Files/Google/Chrome/Application/chrome.exe',headless:true});
 const assert=(v,m)=>{if(!v)throw Error(m)};const passed=n=>{report.checks.push({name:n,status:'PASS'});console.log('PASS: '+n)};
 try{
  const a=before.samples.find(s=>s.user==='research-a');const ctx=await b.newContext({storageState:path.resolve('verification/phase1/.runtime/research-a-browser-state.json')});const page=await ctx.newPage();
  await page.goto(a.notebook_url);await page.locator('.jp-Notebook:visible .jp-CodeCell').first().waitFor({timeout:90000});
  const xsrf=await page.evaluate(()=>decodeURIComponent(document.cookie.split('; ').find(c=>c.startsWith('_xsrf='))?.slice(6)||''));
  const file=await ctx.request.get(access.url+'/user/research-a/api/contents/'+a.folder+'/result.txt',{headers:{'X-XSRFToken':xsrf}});assert(file.status()===200&&(await file.json()).content==='42','A file check: '+file.status()+' '+(await file.text()).slice(0,150));
  const nb=await ctx.request.get(access.url+'/user/research-a/api/contents/'+a.folder+'/research.ipynb',{headers:{'X-XSRFToken':xsrf}});assert(nb.status()===200&&JSON.stringify((await nb.json()).content.cells).includes('84'),'Recreated A server Notebook/output check failed');
  await page.screenshot({path:path.join(root,'research-a-recreated.png')});report.sample_notebook_url=a.notebook_url;await ctx.storageState({path:path.resolve('verification/phase1/.runtime/research-a-browser-state.json')});passed('Recreated personal A Pod opens its original Notebook, output and private file through the authenticated browser');
  const revoked=await b.newContext({storageState:path.resolve('verification/phase1/.runtime/research-b-browser-state.json')});const old=before.samples.find(s=>s.user==='research-b');
  const denied=await revoked.request.get(access.url+'/user/research-b/api/contents/'+old.folder+'/result.txt',{maxRedirects:0});assert([302,403,404].includes(denied.status()),'Old B browser cookie still accesses disabled private server');
  const p=await revoked.newPage();await p.goto(access.url+'/hub/login');await p.locator('#username_input').fill('research-b');await p.locator('#password_input').fill(access.users['research-b']);await p.getByRole('button',{name:'Sign in',exact:true}).click();await p.waitForLoadState('domcontentloaded');assert(new URL(p.url()).pathname==='/hub/login','Disabled B logged in');passed('Disabling B stops its personal server, revokes the old authenticated browser path and rejects password login');
  report.status='PASS';
 }catch(e){report.error=e.stack;}finally{await b.close();await fs.writeFile(path.join(root,'resume-revocation.json'),JSON.stringify(report,null,2)+'\n');}
 console.log(JSON.stringify(report,null,2));if(report.status!=='PASS')process.exitCode=1;
})();
