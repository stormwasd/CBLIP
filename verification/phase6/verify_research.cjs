/* Real per-user JupyterHub browser/HTTP/Kernel verification. No passwords in reports. */
const fs = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require('playwright');

(async () => {
  const access=JSON.parse(await fs.readFile(process.env.CBLIP_RESEARCH_ACCESS,'utf8'));
  const root=process.env.CBLIP_RESEARCH_EVIDENCE || path.resolve('verification/phase6/evidence/research');
  await fs.mkdir(root,{recursive:true});
  const base=access.url;
  const aProfile=process.env.CBLIP_RESEARCH_A_PROFILE||'cpu';
  if(!['cpu','gpu'].includes(aProfile))throw Error('Only configured CPU/GPU acceptance profiles are supported');
  const browser=await chromium.launch({executablePath:'C:/Program Files/Google/Chrome/Application/chrome.exe',headless:true});
  const report={status:'FAIL',checks:[],errors:[],scope:'Real two development identities, native Hub/Lab, separate K8s Pods and PVCs. This browser suite covers CPU isolation; GPU/capacity have separate live evidence. No customer SSO or HA claim.'};
  const clients=[];const nonce=Date.now().toString();
  const assert=(x,m)=>{if(!x)throw Error(m)};
  const passed=name=>{report.checks.push({name,status:'PASS'});console.log('PASS: '+name)};
  async function login(name) {
    const ctx=await browser.newContext({viewport:{width:1440,height:960}});const page=await ctx.newPage();
    page.on('pageerror',e=>report.errors.push(e.message));
    await page.goto(base+'/hub/login');
    await page.locator('#username_input').fill(name);await page.locator('#password_input').fill(access.users[name]);
    await page.getByRole('button',{name:'Sign in',exact:true}).click();
    await page.waitForURL(u=>!u.pathname.endsWith('/login'),{timeout:30000});
    await page.goto(base+'/hub/spawn');
    const profile=name==='research-a'?aProfile:'cpu';
    await Promise.race([page.locator('input[name="profile"][value="'+profile+'"]').waitFor({state:'attached',timeout:150000}),page.waitForURL(u=>u.pathname.startsWith('/user/'+name+'/lab'),{timeout:150000})]);
    if(new URL(page.url()).pathname==='/hub/spawn'){
      await page.locator('input[name="profile"][value="'+profile+'"]').check();
      await page.screenshot({path:path.join(root,name+'-profile.png')});
      await page.locator('input[type="submit"],button[type="submit"]').click();
    }
    await page.waitForURL(u=>u.pathname.startsWith('/user/'+name+'/lab'),{timeout:180000});
    await page.locator('#jp-main-dock-panel').waitFor({timeout:60000});
    const client={name,ctx,page,prefix:base+'/user/'+name,folder:'phase6-'+nonce};clients.push(client);
    await page.goto(client.prefix+'/lab/workspaces/accept-'+nonce);
    await page.locator('#jp-main-dock-panel').waitFor({timeout:60000});
    // Previous interrupted acceptance tabs may have started their own Kernels.
    // Only retire this verifier's named fixtures, never arbitrary user work.
    const sessions=await (await request(client,'GET','/api/sessions')).json();
    for(const row of sessions)if(row.path.startsWith('phase6-'))await request(client,'DELETE','/api/sessions/'+row.id);
    return client;
  }
  async function request(client,method,suffix,body) {
    const token=await client.page.evaluate(()=>decodeURIComponent(document.cookie.split('; ').find(c=>c.startsWith('_xsrf='))?.slice(6)||''));
    const response=await client.ctx.request.fetch(client.prefix+suffix,{method,data:body,headers:{'X-XSRFToken':token}});
    assert(response.ok(),method+' '+suffix+' '+response.status()+' '+(await response.text()).slice(0,180));
    return response;
  }
  async function execute(client,session,code) {
    return client.page.evaluate(async ({prefix,session,code})=>new Promise((resolve,reject)=>{
      const socket=new WebSocket(prefix.replace(/^http/,'ws')+'/api/kernels/'+session.kernel.id+'/channels?session_id='+session.id);
      const id='research-'+Date.now()+'-'+Math.random().toString(16).slice(2);const outputs=[];let reply=null,idle=false;
      const timer=setTimeout(()=>{socket.close();reject(Error('Kernel protocol deadline'))},30000);
      socket.onopen=()=>socket.send(JSON.stringify({header:{msg_id:id,username:'owned-research-acceptance',session:session.id,msg_type:'execute_request',version:'5.3'},parent_header:{},metadata:{},channel:'shell',buffers:[],content:{code,silent:false,store_history:true,user_expressions:{},allow_stdin:false,stop_on_error:true}}));
      socket.onmessage=event=>{if(typeof event.data!=='string')return;const m=JSON.parse(event.data);if(m.parent_header?.msg_id!==id)return;
        if(m.header.msg_type==='stream')outputs.push({output_type:'stream',name:m.content.name,text:m.content.text});
        if(m.header.msg_type==='error')outputs.push({output_type:'error',...m.content});
        if(m.header.msg_type==='execute_reply')reply=m.content;
        if(m.header.msg_type==='status'&&m.content.execution_state==='idle')idle=true;
        if(reply&&idle){clearTimeout(timer);socket.close();resolve({reply,outputs})}};
      socket.onerror=()=>{clearTimeout(timer);reject(Error('Kernel channel failed'))};
    }),{prefix:client.prefix,session,code});
  }
  try {
    const anonymous=await browser.newContext();const denied=await anonymous.request.get(base+'/user/research-a/api/contents',{maxRedirects:0});assert([302,403].includes(denied.status()),'Anonymous private space accessible');await anonymous.close();
    const disabled=await browser.newContext();const dp=await disabled.newPage();await dp.goto(base+'/hub/login');await dp.locator('#username_input').fill('research-disabled');await dp.locator('#password_input').fill(access.users['research-disabled']);await dp.getByRole('button',{name:'Sign in',exact:true}).click();await dp.waitForLoadState('domcontentloaded');assert(new URL(dp.url()).pathname==='/hub/login','Disabled account authenticated');await disabled.close();passed('Anonymous private-space access and disabled development identity are denied');
    const a=await login('research-a');const b=await login('research-b');passed('Two independent development identities open their own native editable JupyterLab');
    const adminDenied=await a.ctx.request.get(base+'/hub/api/users',{maxRedirects:0});assert(adminDenied.status()===403,'Normal research identity can enumerate/manage Hub users');
    for (const [client,value] of [[a,42],[b,-7]]) {
      await request(client,'PUT','/api/contents/'+client.folder,{type:'directory'});
      const nb={nbformat:4,nbformat_minor:5,metadata:{kernelspec:{name:'python3',display_name:'Python 3',language:'python'}},cells:[]};
      await request(client,'PUT','/api/contents/'+client.folder+'/research.ipynb',{type:'notebook',format:'json',content:nb});
      const session=await (await request(client,'POST','/api/sessions',{path:client.folder+'/research.ipynb',name:'research.ipynb',type:'notebook',kernel:{name:'python3'}})).json();client.session=session;
      let code=`from pathlib import Path\nimport os\nvalue=${value}\nassert os.getuid()!=0\nassert not Path('/var/run/secrets/kubernetes.io/serviceaccount/token').exists()\nassert not Path('/workspace').is_mount()\nassert not any(Path('/workspace').iterdir())\nassert not Path('/projects').exists()\nassert not Path('/checkpoints').exists()\nPath('result.txt').write_text(str(value))\nprint(value*2)`;
      if(client.name==='research-a'&&aProfile==='gpu')code+='\nfrom cblip_gpu import vector_add\ngpu_result=vector_add()\nprint(gpu_result)';
      const result=await execute(client,session,code);assert(result.reply.status==='ok',JSON.stringify(result));assert(JSON.stringify(result.outputs).includes(String(value*2)),'Wrong user output');
      if(client.name==='research-a'&&aProfile==='gpu'){
        assert(JSON.stringify(result.outputs).includes('CUDA Driver API'),'GPU Notebook did not return actual CUDA result');
        passed('Native GPU profile executes CUDA through a real Notebook Kernel and persists numerical output');
      }
      nb.cells=[{id:'initial',cell_type:'code',metadata:{},source:code,execution_count:result.reply.execution_count,outputs:result.outputs}];
      await request(client,'PUT','/api/contents/'+client.folder+'/research.ipynb',{type:'notebook',format:'json',content:nb});
      const file=await (await request(client,'GET','/api/contents/'+client.folder+'/result.txt')).json();assert(file.content===String(value),'Private result differs');
      await client.page.goto(client.prefix+'/lab/workspaces/accept-'+nonce+'/tree/'+client.folder+'/research.ipynb');await client.page.locator('.jp-Notebook:visible .jp-CodeCell').first().waitFor({timeout:60000});
      assert(await client.page.locator('.jp-NotebookPanel-toolbar [data-command="notebook:run-cell-and-select-next"]:visible').count()>0,'Research execution control unexpectedly removed');
      await client.page.screenshot({path:path.join(root,client.name+'.png')});
    }
    passed('Each user creates/saves an editable Notebook, executes real Python with independent variables, and reads their own persisted result');
    for(const [owner,other] of [[a,b],[b,a]]){
      const denied=await owner.ctx.request.get(other.prefix+'/api/contents/'+other.folder+'/result.txt',{maxRedirects:0});assert([302,403].includes(denied.status()),'Cross-user file API accessible');
      const deniedKernel=await owner.ctx.request.get(other.prefix+'/api/kernels/'+other.session.kernel.id,{maxRedirects:0});assert([302,403].includes(deniedKernel.status()),'Cross-user Kernel API accessible');
    }
    passed('Cross-user Notebook/result and Kernel endpoints deny the other identity');
    const info=await execute(a,a.session,"from pathlib import Path\nassert not Path('/home/research-b').exists()\nassert value==42\nprint('PRIVATE_MOUNTS_CONFIRMED')");assert(info.reply.status==='ok','Python isolation assertion failed');
    const token=await a.page.evaluate(()=>decodeURIComponent(document.cookie.split('; ').find(c=>c.startsWith('_xsrf='))?.slice(6)||''));
    const racing=await Promise.all([0,1].map(()=>a.ctx.request.post(a.prefix+'/api/kernels',{data:{name:'python3'},headers:{'X-XSRFToken':token}})));
    assert(racing.map(r=>r.status()).sort().join(',')==='201,429','Concurrent Kernel count statuses: '+racing.map(r=>r.status()).join(','));
    const second=await racing.find(r=>r.status()===201).json();await request(a,'DELETE','/api/kernels/'+second.id);
    passed('Non-root research Python has no business/cluster mounts; personal Kernel count limit rejects an extra Kernel');
    report.samples=clients.map(c=>({user:c.name,folder:c.folder,notebook_url:c.prefix+'/lab/tree/'+c.folder+'/research.ipynb',kernel_id:c.session.kernel.id,session_id:c.session.id}));
    for(const c of clients)await c.ctx.storageState({path:path.resolve('verification/phase1/.runtime/'+c.name+'-browser-state.json')});
    const aCookies=await a.ctx.cookies(a.prefix+'/api/contents');
    const hubCookies=await a.ctx.cookies(base+'/hub/api/user');
    const environment={name:'Private live research cookies',values:[
      {key:'base_url',value:base},{key:'folder',value:a.folder},{key:'expected_profile',value:aProfile},
      {key:'user_cookie',value:aCookies.map(c=>c.name+'='+c.value).join('; ')},
      {key:'user_xsrf',value:decodeURIComponent(aCookies.find(c=>c.name==='_xsrf')?.value||'')},
      {key:'hub_cookie',value:hubCookies.map(c=>c.name+'='+c.value).join('; ')},
      {key:'hub_xsrf',value:decodeURIComponent(hubCookies.find(c=>c.name==='_xsrf')?.value||'')}]};
    await fs.writeFile(path.resolve('verification/phase1/.runtime/research.environment.json'),JSON.stringify(environment));
    assert(report.errors.length===0,'Browser errors: '+report.errors.join('; '));report.status='PASS';
  } catch(error){report.error=error.stack;for(const c of clients)await c.page.screenshot({path:path.join(root,c.name+'-failure.png')}).catch(()=>{});}
  finally{await browser.close();await fs.writeFile(path.join(root,'browser-acceptance.json'),JSON.stringify(report,null,2)+'\n');}
  console.log(JSON.stringify(report,null,2));if(report.status!=='PASS')process.exitCode=1;
})();
