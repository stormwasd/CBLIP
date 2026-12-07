/* Real password-authenticated, read-only Jupyter acceptance. No code execution. */
const fs = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require('playwright');

(async () => {
  const evidence = process.env.CBLIP_VIEWER_EVIDENCE_DIR || path.resolve(__dirname, '../../../verification/phase2/evidence');
  const live = JSON.parse(await fs.readFile(process.env.CBLIP_VIEWER_LIVE_REPORT || path.join(evidence, 'linux-live-acceptance.json'), 'utf8'));
  if (live.status !== 'PASS') throw Error('Successful live task acceptance required');
  const { password } = JSON.parse(await fs.readFile(process.env.CBLIP_ACCESS_FILE, 'utf8'));
  const url = new URL(live.sample_notebook_url);
  const base = url.origin + '/tasks';
  const notebookPath = decodeURIComponent(url.pathname.split('/lab/tree/')[1]);
  const browser = await chromium.launch({ executablePath: process.env.CBLIP_CHROME || 'C:/Program Files/Google/Chrome/Application/chrome.exe', headless: true });
  const context = await browser.newContext({ viewport: { width: 1440, height: 960 } });
  const page = await context.newPage();
  const unexpectedExecutionRequests = [];
  page.on('request', request => {
    if (request.method() === 'POST' && /\/api\/(kernels|sessions)(?:\/|\?|$)/.test(request.url())) unexpectedExecutionRequests.push(request.url());
  });
  const report = { status: 'FAIL', checks: [], console_errors: [], expected_authorization_errors: [], task_id: live.sample_task_id,
    scope: 'Real authenticated project-A read-only Jupyter viewer; development shared password, no SSO or per-user business authorization claim.' };
  page.on('pageerror', error => {
    if (/User is not authorized to read on resource: (nbconvert|kernels|sessions)/.test(error.message)) report.expected_authorization_errors.push(error.message);
    else report.console_errors.push(error.message);
  });
  const assert = (value, message) => { if (!value) throw Error(message); };
  const passed = name => { report.checks.push({ name, status: 'PASS' }); console.log('PASS: ' + name); };
  try {
    await page.goto(base + '/login');
    await page.locator('#password_input').fill(password);
    await Promise.all([page.waitForURL(u => !u.pathname.endsWith('/login')), page.getByRole('button', { name: 'Log in', exact: true }).click()]);
    passed('Existing development password authenticates to the separate task viewer');
    // GET through the authenticated browser context, without a service token.
    const response = await context.request.get(base + '/api/contents/' + notebookPath);
    assert(response.status() === 200, 'Cannot read task Notebook');
    const model = await response.json();
    assert(model.content.metadata.cblip_task.id === live.sample_task_id, 'Wrong task Notebook');
    const cells = model.content.cells;
    assert(cells.some(c => (c.outputs || []).some(o => JSON.stringify(o).includes('84'))), 'Output 84 missing');
    assert(cells.some(c => (c.outputs || []).some(o => JSON.stringify(o).includes('126'))), 'Output 126 missing');
    if (process.env.CBLIP_VIEWER_EXPECT_PYTHON_ERROR !== 'false') assert(cells.some(c => (c.outputs || []).some(o => o.ename === 'ZeroDivisionError')), 'Persisted Python error missing');
    passed('Viewer reads the same durable task code and outputs 84/126' + (process.env.CBLIP_VIEWER_EXPECT_PYTHON_ERROR !== 'false' ? ' with the expected Python failure' : ' after checkpoint recovery'));
    await page.goto(live.sample_notebook_url);
    await page.locator('.jp-Notebook:visible .jp-CodeCell').first().waitFor({ timeout: 60000 });
    await page.waitForFunction(() => [...document.querySelectorAll('.jp-OutputArea-output')].some(e => e.textContent.includes('126')), null, { timeout: 30000 });
    assert(await page.locator('dialog:visible').count() === 0, 'Opening a result Notebook must not ask to select/start a Kernel');
    const config = await page.locator('#jupyter-config-data').textContent();
    assert(String(JSON.parse(config).notebookStartsKernel).toLowerCase() === 'false', 'Viewer must explicitly disable automatic Kernel selection');
    passed('Notebook opens directly without a Kernel dialog or session creation');
    const no = page.getByRole('button', { name: 'No', exact: true });
    if (await no.isVisible()) await no.click();
    assert(await page.getByRole('menuitem', { name: 'Run', exact: true }).count() === 0, 'Run menu still visible');
    assert(await page.getByRole('menuitem', { name: 'Kernel', exact: true }).count() === 0, 'Kernel menu still visible');
    assert(await page.locator('.jp-NotebookPanel-toolbar [data-command="notebook:run-cell-and-select-next"]:visible').count() === 0, 'Run toolbar still visible');
    const notice = await page.locator('.jp-NotebookPanel-toolbar').evaluate(e => getComputedStyle(e, '::before').content);
    assert(notice.includes('任务结果查看'), 'Result viewer notice missing');
    await page.locator('.jp-CodeCell:visible').first().click({ position: { x: 20, y: 20 } });
    await page.keyboard.press('Shift+Enter');
    await page.reload();
    await page.locator('.jp-Notebook:visible .jp-CodeCell').first().waitFor({ timeout: 60000 });
    assert(await page.locator('dialog:visible').count() === 0, 'Reload/shortcut opened a Kernel dialog');
    assert(unexpectedExecutionRequests.length === 0, 'Viewer attempted session/Kernel creation: ' + unexpectedExecutionRequests.join(', '));
    report.viewer_generated_execution_requests = [...unexpectedExecutionRequests];
    passed('Read-only notice and reduced controls persist on refresh; Shift+Enter sends no execution request');
    await page.waitForFunction(() => [...document.querySelectorAll('.jp-OutputArea-output')].some(e => e.textContent.includes('126')), null, { timeout: 30000 });
    const csvName = process.env.CBLIP_VIEWER_CSV_FILE || 'final.csv';
    const csvItem = page.getByRole('listitem', { name: new RegExp('^Name: ' + csvName.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + ' ') });
    await csvItem.waitFor({ timeout: 15000 });
    await page.screenshot({ path: path.join(evidence, 'linux-task-viewer-notebook.png') });
    passed('Native JupyterLab renders the service-generated Notebook and retained output');
    const filePath = notebookPath.slice(0, notebookPath.lastIndexOf('/') + 1) + csvName;
    const csv = await context.request.get(base + '/api/contents/' + filePath);
    assert(csv.status() === 200 && (await csv.json()).content === 'value\n126\n', 'Shared result CSV differs');
    await csvItem.dblclick();
    await page.locator('.jp-CSVViewer:visible').waitFor({ timeout: 30000 });
    await page.waitForFunction(() => [...document.querySelectorAll('.jp-CSVViewer canvas')].some(c => c.width > 200 && c.height > 100), null, { timeout: 15000 });
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await page.screenshot({ path: path.join(evidence, 'linux-task-viewer-csv.png') });
    passed('The same remote result file is visible in the native CSV viewer');
    const escapePath = notebookPath.slice(0, notebookPath.lastIndexOf('/') + 1) + 'escape';
    const escape = await context.request.get(base + '/api/contents/' + escapePath);
    assert(escape.status() === 404 || escape.status() === 403, 'Viewer follows task symlink outside project root');
    const rawEscape = await context.request.get(base + '/files/' + escapePath);
    assert(rawEscape.status() === 404 || rawEscape.status() === 403, 'Raw download follows task symlink');
    const rawCsv = await context.request.get(base + '/files/' + filePath);
    assert(rawCsv.status() === 200 && (await rawCsv.text()) === 'value\n126\n', 'Raw CSV download differs');
    passed(process.env.CBLIP_VIEWER_EXPECT_SYMLINK === 'false' ? 'Raw result download matches; absent path remains hidden' : 'Viewer cannot follow a task-created symlink outside the project root');
    const denials = await page.evaluate(async ({ base, notebookPath, model }) => {
      const cookie = document.cookie.split('; ').find(c => c.startsWith('_xsrf='));
      const headers = { 'Content-Type': 'application/json', 'X-XSRFToken': decodeURIComponent(cookie?.slice(6) || '') };
      const attempts = [
        ['save', '/api/contents/' + notebookPath, 'PUT', { type: 'notebook', format: 'json', content: model.content }],
        ['kernel-create', '/api/kernels', 'POST', { name: 'python3' }],
        ['session-create', '/api/sessions', 'POST', { path: notebookPath, type: 'notebook', kernel: { name: 'python3' } }],
        ['terminal-create', '/api/terminals', 'POST', {}]
      ];
      const results = [];
      for (const [name, endpoint, method, payload] of attempts) {
        const r = await fetch(base + endpoint, { method, headers, body: JSON.stringify(payload) });
        results.push({ name, status: r.status, body: (await r.text()).slice(0, 300) });
      }
      return results;
    }, { base, notebookPath, model });
    assert(denials.every(r => r.status === 403 || (r.name === 'terminal-create' && r.status === 404)), JSON.stringify(denials));
    report.denied_requests = denials;
    passed('Authenticated save, Kernel creation, session creation and terminal creation cannot bypass the task service');
    const exported = await context.request.get(base + '/nbconvert/html/' + notebookPath);
    assert(exported.status() === 403, 'Dynamic Notebook exporter unexpectedly accessible');
    passed('Dynamic Notebook export is denied rather than invoking server-side exporters');
    const channels = await context.request.get(base + '/api/kernels/00000000-0000-4000-8000-000000000000/channels');
    assert(channels.status() === 403, 'Kernel channel authorization did not reject before lookup');
    const wsResult = await page.evaluate(base => new Promise(resolve => {
      const socket = new WebSocket(base.replace(/^http/, 'ws') + '/api/kernels/00000000-0000-4000-8000-000000000000/channels');
      let opened = false;
      const timer = setTimeout(() => { socket.close(); resolve({ opened, timeout: true }); }, 5000);
      socket.onopen = () => { opened = true; socket.close(); };
      socket.onclose = () => { clearTimeout(timer); resolve({ opened, timeout: false }); };
      socket.onerror = () => { clearTimeout(timer); resolve({ opened, timeout: false }); };
    }), base);
    assert(!wsResult.opened && !wsResult.timeout, 'Kernel WebSocket unexpectedly opened or did not reject promptly');
    report.websocket = wsResult;
    passed('Authenticated viewer cannot open a Kernel execution WebSocket');
    if (process.env.CBLIP_VIEWER_ENV_FILE) {
      const cookies = await context.cookies(base + '/');
      const xsrf = cookies.find(c => c.name === '_xsrf');
      assert(xsrf && cookies.some(c => c.name !== '_xsrf'), 'Viewer cookies were not exported');
      await fs.writeFile(process.env.CBLIP_VIEWER_ENV_FILE, JSON.stringify({ name: 'Private live viewer acceptance', values: [
        { key: 'viewer_base', value: base }, { key: 'notebook_path', value: notebookPath },
        { key: 'escape_path', value: escapePath }, { key: 'file_path', value: filePath },
        { key: 'viewer_cookie', value: cookies.map(c => c.name + '=' + c.value).join('; ') },
        { key: 'viewer_xsrf', value: xsrf?.value || '' }
      ] }, null, 2));
    }
    assert(report.console_errors.length === 0, 'Unexpected frontend errors: ' + report.console_errors.join('; '));
    report.status = 'PASS';
  } catch (error) {
    report.error = error.message;
    await page.screenshot({ path: path.join(evidence, 'linux-task-viewer-failure.png') });
  } finally {
    await browser.close();
    await fs.writeFile(path.join(evidence, 'linux-task-viewer.json'), JSON.stringify(report, null, 2) + '\n');
  }
  console.log(JSON.stringify(report, null, 2));
  if (report.status !== 'PASS') process.exitCode = 1;
})();
