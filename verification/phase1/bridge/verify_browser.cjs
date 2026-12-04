/* Real browser acceptance of the same recovered remote session. */
const fs = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require('playwright');

(async () => {
  const evidence = path.resolve(__dirname, '../evidence');
  const backend = JSON.parse(await fs.readFile(path.join(evidence, 'linux-runtime-bridge.json'), 'utf8'));
  if (backend.status !== 'PASS' || !backend.retained_for_manual_acceptance) throw Error('Retained successful bridge sample required');
  const { password } = JSON.parse(await fs.readFile(process.env.CBLIP_ACCESS_FILE, 'utf8'));
  const base = new URL(backend.notebook_url).origin + '/runtime';
  const marker = 'BROWSER_RESTORED_' + Date.now().toString(36);
  const browser = await chromium.launch({ executablePath: process.env.CBLIP_CHROME || 'C:/Program Files/Google/Chrome/Application/chrome.exe', headless: true });
  const context = await browser.newContext({ viewport: { width: 1440, height: 960 } });
  const page = await context.newPage();
  const report = { status: 'FAIL', checks: [], console_errors: [], api_errors: [], task_id: backend.task_id,
    kernel_id: backend.final_kernel_id, scope: 'Actual password-authenticated Jupyter browser reads persisted remote output, attaches to restored remote Kernel, executes a new cell and views CSV. Shared fixture identity; no production authorization or automatic UI recovery claim.' };
  const channels = [];
  page.on('pageerror', e => report.console_errors.push(e.message));
  page.on('response', r => { if (r.url().includes('/runtime/api/') && r.status() >= 400) report.api_errors.push({ url: r.url().split('?')[0], status: r.status() }); });
  page.on('websocket', ws => { if (ws.url().includes('/channels')) channels.push(ws.url().split('?')[0]); });
  const assert = (value, message) => { if (!value) throw Error(message); };
  const passed = name => report.checks.push({ name, status: 'PASS' });
  try {
    await page.goto(base + '/login');
    await page.locator('#password_input').fill(password);
    await Promise.all([page.waitForURL(u => !u.pathname.endsWith('/login')), page.getByRole('button', { name: 'Log in', exact: true }).click()]);
    passed('Existing development lab password authenticates to the dedicated remote-runtime lab');
    await page.goto(base + '/lab/workspaces/check-' + marker.toLowerCase() + '/tree/' + backend.notebook_path);
    await page.locator('.jp-Notebook:visible .jp-CodeCell .cm-content').first().waitFor({ timeout: 60000 });
    const news = page.getByRole('button', { name: 'No', exact: true });
    if (await news.isVisible()) await news.click();
    const notebook = page.locator('.jp-Notebook:visible');
    assert(await notebook.count() === 1, 'Exactly one sample Notebook must be open');
    const contents = await context.request.get(base + '/api/contents/' + backend.notebook_path);
    assert(contents.status() === 200, 'Browser cannot read program-created Notebook');
    const document = (await contents.json()).content;
    assert(document.metadata.cblip_demo.task_id === backend.task_id && document.metadata.cblip_demo.generation === 3, 'Wrong sample/generation');
    assert(document.cells.some(c => (c.outputs || []).some(o => o.ename === 'ZeroDivisionError')), 'Remote error missing');
    passed('Program-created Notebook loads in the native frontend with remote output and expected error');
    const sessions = await context.request.get(base + '/api/sessions');
    assert((await sessions.json()).some(s => s.path === backend.notebook_path && s.kernel.id === backend.final_kernel_id), 'Browser session does not match restored remote Kernel');
    const kernels = await context.request.get(base + '/api/kernels');
    assert(kernels.status() === 200 && (await kernels.json()).some(k => k.id === backend.final_kernel_id), 'Authenticated remote Kernel listing unavailable');
    await notebook.locator('.jp-Cell').last().click();
    await page.keyboard.press('Escape');
    await page.keyboard.press('b');
    await page.keyboard.press('Enter');
    await page.keyboard.insertText(`print('${marker}', double(a))\nimport socket\nprint('REMOTE_POD', socket.gethostname())`);
    await page.keyboard.press('Shift+Enter');
    await page.waitForFunction(text => [...document.querySelectorAll('.jp-OutputArea-output')].some(e => e.textContent.includes(text + ' 84')), marker, { timeout: 45000 });
    assert(channels.some(url => url.includes('/' + backend.final_kernel_id + '/channels')), 'Browser WebSocket did not attach to retained Kernel');
    passed('A newly typed browser cell uses restored double(a)=84 in the same remote Kernel via Jupyter WebSocket');
    await page.keyboard.press('Escape');
    await page.keyboard.press('Control+s');
    let saved = false;
    for (let attempt = 0; attempt < 40; attempt++) {
      const response = await context.request.get(base + '/api/contents/' + backend.notebook_path);
      const cells = (await response.json()).content.cells;
      saved = cells.some(c => (c.outputs || []).some(o => o.output_type === 'stream' && String(o.text).includes(marker + ' 84')));
      if (saved) break;
      await new Promise(resolve => setTimeout(resolve, 250));
    }
    assert(saved, 'Browser execution output not saved');
    await page.screenshot({ path: path.join(evidence, 'linux-runtime-bridge-notebook.png') });
    passed('Browser-added code and output are saved to the same shared Notebook');
    const file = await context.request.get(base + '/api/contents/' + backend.task_id + '/final.csv');
    assert(file.status() === 200 && (await file.json()).content === 'value\n126\n', 'Browser cannot read remote CSV');
    await page.getByRole('listitem', { name: /^Name: final\.csv / }).dblclick();
    await page.locator('.jp-CSVViewer:visible').waitFor({ timeout: 15000 });
    await page.screenshot({ path: path.join(evidence, 'linux-runtime-bridge-csv.png') });
    passed('Remote final.csv is visible and opens in the native CSV viewer');
    assert(report.console_errors.length === 0 && report.api_errors.length === 0, 'Frontend or API errors detected');
    report.status = 'PASS';
  } catch (e) {
    report.error = e.message;
    await page.screenshot({ path: path.join(evidence, 'linux-runtime-bridge-browser-failure.png') });
  } finally {
    await browser.close();
    await fs.writeFile(path.join(evidence, 'linux-runtime-bridge-browser.json'), JSON.stringify(report, null, 2) + '\n');
  }
  console.log(JSON.stringify(report, null, 2));
  if (report.status !== 'PASS') process.exitCode = 1;
})();
