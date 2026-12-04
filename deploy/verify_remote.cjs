/* Re-runnable LAN deployment checks. Credentials are read from an ignored file. */
const fs = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require('playwright');
const base = process.env.CBLIP_BASE_URL || 'http://192.168.0.24:18764';
const evidence = path.resolve(__dirname, '../verification/phase1/evidence');

(async () => {
  const accessFile = process.env.CBLIP_ACCESS_FILE;
  if (!accessFile) throw Error('CBLIP_ACCESS_FILE must point to a private access.json');
  const { password } = JSON.parse(await fs.readFile(accessFile, 'utf8'));
  await fs.mkdir(evidence, { recursive: true });
  const browser = await chromium.launch({
    executablePath: process.env.CBLIP_CHROME || 'C:/Program Files/Google/Chrome/Application/chrome.exe',
    headless: true,
  });
  const report = { status: 'FAIL', base_url: base, scope: 'LAN deployment: password login, real Python execution, shared development-identity RTC and persistent Notebook. Not business SSO, authorization isolation or production HA.', checks: [] };
  const previousReportPath = path.join(evidence, 'linux-deployment.json');
  const notebookName = process.argv.includes('--check-persistence')
    ? JSON.parse(await fs.readFile(previousReportPath, 'utf8')).notebook_path
    : 'deployment-check-' + Date.now().toString(36) + '.ipynb';
  if (!notebookName || !/^deployment-check-[a-z0-9]+\.ipynb$/.test(notebookName)) throw Error('Valid deployment Notebook reference required');
  report.notebook_path = notebookName;
  const contexts = [];
  const assert = (condition, message) => { if (!condition) throw Error(message); };
  const passed = name => report.checks.push({ name, status: 'PASS' });
  const authContext = async () => {
    const context = await browser.newContext({ viewport: { width: 1360, height: 900 } });
    contexts.push(context);
    const page = await context.newPage();
    await page.goto(base + '/jupyter/login');
    await page.locator('#password_input').fill(password);
    await Promise.all([page.waitForURL(url => !url.pathname.endsWith('/login')), page.getByRole('button', { name: /Log in|登录/ }).click()]);
    return { context, page };
  };
  const dismissDialogs = async page => {
    const news = page.getByRole('button', { name: 'No', exact: true });
    if (await news.isVisible()) await news.click();
    const dialog = page.getByRole('dialog').filter({ hasText: 'Select Kernel' });
    if (await dialog.isVisible()) {
      await dialog.getByRole('button', { name: 'Select', exact: true }).click();
    }
  };
  try {
    const publicContext = await browser.newContext(); contexts.push(publicContext);
    const page = await publicContext.newPage();
    const consoleErrors = [];
    page.on('pageerror', error => consoleErrors.push(error.message));
    const rootResponse = await page.goto(base + '/');
    assert(rootResponse.status() === 200, 'Landing page failed');
    assert((await page.locator('h1').innerText()).includes('算力中心'), 'Landing page blank');
    assert((await publicContext.request.get(base + '/healthz')).status() === 200, 'Web health failed');
    passed('Landing page and web health reachable from development PC');
    await page.getByRole('link', { name: '打开未确认原型' }).click();
    await page.locator('#content h1').waitFor();
    assert((await page.locator('.prototype').innerText()).includes('未确认'), 'Prototype approval label missing');
    assert(await page.locator('[data-page]').count() === 8, 'Prototype navigation incomplete');
    await page.locator('[data-page=resources]').click();
    await page.locator('#users').waitFor();
    passed('Unapproved prototype loads and navigates on Linux');
    const denied = await publicContext.request.get(base + '/jupyter/api/contents', { maxRedirects: 0 });
    assert([302, 401, 403].includes(denied.status()), 'Anonymous Notebook API was not blocked');
    passed('Anonymous Notebook data access blocked');
    await page.goto(base + '/jupyter/login');
    await page.locator('#password_input').fill('deliberately-wrong-password');
    await page.getByRole('button', { name: /Log in|登录/ }).click();
    await page.locator('#password_input').waitFor();
    assert(page.url().includes('/login'), 'Invalid password accepted');
    passed('Wrong password rejected');
    const a = await authContext(), b = await authContext();
    passed('Two independent browser sessions authenticated');
    if (process.argv.includes('--check-persistence')) {
      const response = await a.context.request.get(base + '/jupyter/api/contents/' + notebookName);
      assert(response.status() === 200, 'Notebook missing after recreate');
      const content = (await response.json()).content;
      const serialized = JSON.stringify(content);
      assert(serialized.includes('author-A') && serialized.includes('author-B'), 'Collaborative data missing');
      assert(serialized.includes('84'), 'Execution output missing');
      passed('Notebook, collaborative changes and Python output survived container recreation');
      const reconnectKey = Date.now().toString(36);
      await Promise.all([
        a.page.goto(base + '/jupyter/lab/workspaces/reconnect-a-' + reconnectKey + '/tree/' + notebookName),
        b.page.goto(base + '/jupyter/lab/workspaces/reconnect-b-' + reconnectKey + '/tree/' + notebookName),
      ]);
      for (const p of [a.page, b.page]) {
        await p.locator('.jp-Notebook:visible .jp-CodeCell').first().waitFor({ timeout: 60000 });
        await dismissDialogs(p);
      }
      const reconnectEditor = a.page.locator('.jp-Notebook:visible .cm-content').first();
      await reconnectEditor.click();
      await reconnectEditor.press('Control+End');
      const reconnectMarker = '# reconnect-' + reconnectKey;
      await a.page.keyboard.insertText('\n' + reconnectMarker);
      await b.page.waitForFunction(marker => [...document.querySelectorAll('.jp-Notebook')].filter(e => e.getBoundingClientRect().width > 0).some(e => e.querySelector('.cm-content')?.textContent.includes(marker)), reconnectMarker, { timeout: 15000 });
      passed('Real-time WebSocket collaboration resumed after container recreation');
    } else {
      const cookies = await a.context.cookies(base + '/jupyter/');
      const xsrf = cookies.find(cookie => cookie.name === '_xsrf');
      assert(xsrf, 'Missing CSRF cookie');
      const notebook = {
        nbformat: 4, nbformat_minor: 5,
        metadata: { kernelspec: { name: 'python3', display_name: 'Python 3', language: 'python' } },
        cells: [{ cell_type: 'code', id: 'deployment-shared-cell', metadata: {}, execution_count: null, outputs: [], source: ['value = 42\n', 'print(value * 2)'] }],
      };
      const put = await a.context.request.put(base + '/jupyter/api/contents/' + notebookName, {
        headers: { 'X-XSRFToken': xsrf.value }, data: { type: 'notebook', format: 'json', content: notebook },
      });
      assert(put.ok(), 'Could not create verification Notebook');
      const workspaceKey = Date.now().toString(36);
      await Promise.all([
        a.page.goto(base + '/jupyter/lab/workspaces/check-a-' + workspaceKey + '/tree/' + notebookName),
        b.page.goto(base + '/jupyter/lab/workspaces/check-b-' + workspaceKey + '/tree/' + notebookName),
      ]);
      for (const p of [a.page, b.page]) {
        await p.locator('.jp-Notebook:visible .jp-CodeCell').first().waitFor({ timeout: 60000 });
        assert(await p.locator('.jp-Notebook').count() === 1, 'Verification workspace must contain exactly one Notebook');
        await dismissDialogs(p);
        await p.locator('.jp-Notebook:visible .jp-CodeCell').first().dblclick();
        await p.waitForFunction(() => [...document.querySelectorAll('.jp-Notebook')].filter(e => e.getBoundingClientRect().width > 0).some(e => e.querySelector('.cm-content')?.textContent.includes('print(value * 2)')), null, { timeout: 15000 });
      }
      const ea = a.page.locator('.jp-Notebook:visible .cm-content').first();
      const eb = b.page.locator('.jp-Notebook:visible .cm-content').first();
      const suffix = Date.now().toString(36);
      const ma = '# author-A-' + suffix, mb = '# author-B-' + suffix;
      await ea.click(); await ea.press('Control+End'); await a.page.keyboard.insertText('\n' + ma);
      await b.page.waitForFunction(marker => [...document.querySelectorAll('.jp-Notebook')].filter(e => e.getBoundingClientRect().width > 0).some(e => e.querySelector('.cm-content')?.textContent.includes(marker)), ma, { timeout: 15000 });
      await eb.click(); await eb.press('Control+End'); await b.page.keyboard.insertText('\n' + mb);
      await a.page.waitForFunction(marker => [...document.querySelectorAll('.jp-Notebook')].filter(e => e.getBoundingClientRect().width > 0).some(e => e.querySelector('.cm-content')?.textContent.includes(marker)), mb, { timeout: 15000 });
      assert((await ea.innerText()) === (await eb.innerText()), 'Shared document did not converge');
      passed('Both authors real changes synchronized through Nginx WebSocket proxy');
      await ea.click(); await ea.press('Shift+Enter');
      await a.page.waitForFunction(() => [...document.querySelectorAll('.jp-Notebook')].filter(e => e.getBoundingClientRect().width > 0).some(e => [...e.querySelectorAll('.jp-OutputArea-output')].some(o => o.textContent.trim() === '84')), null, { timeout: 30000 });
      passed('Real Linux Python kernel executed and returned 84');
      let saved = false;
      for (let i = 0; i < 40; i++) {
        const response = await a.context.request.get(base + '/jupyter/api/contents/' + notebookName);
        const serialized = JSON.stringify((await response.json()).content);
        if (serialized.includes(ma) && serialized.includes(mb) && serialized.includes('84')) { saved = true; break; }
        await new Promise(resolve => setTimeout(resolve, 300));
      }
      assert(saved, 'Notebook changes/output not persisted');
      passed('Both collaborative changes and execution output persisted');
      await a.page.screenshot({ path: path.join(evidence, 'linux-jupyter.png'), fullPage: true });
    }
    assert(consoleErrors.length === 0, 'Landing/prototype JavaScript errors');
    passed('Landing and prototype have no page JavaScript errors');
    await page.goto(base + '/');
    await page.screenshot({ path: path.join(evidence, 'linux-landing.png'), fullPage: true });
    report.status = 'PASS';
  } catch (error) {
    report.error = error.message;
    for (const [i, context] of contexts.entries()) {
      const p = context.pages()[0];
      if (p) {
        await p.screenshot({ path: path.join(evidence, 'linux-failure-' + i + '.png'), fullPage: true }).catch(() => {});
        report['page_' + i] = (await p.locator('body').innerText().catch(() => '')).slice(-1000);
      }
    }
  } finally {
    await browser.close();
    const file = process.argv.includes('--check-persistence') ? 'linux-persistence.json' : 'linux-deployment.json';
    await fs.writeFile(path.join(evidence, file), JSON.stringify(report, null, 2));
  }
  console.log(JSON.stringify(report, null, 2));
  if (report.status !== 'PASS') process.exitCode = 1;
})().catch(error => { console.error(error.message); process.exitCode = 1; });
