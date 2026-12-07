/* Native Grafana acceptance. Private access file stays outside Git. */
const fs = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require('playwright');

(async () => {
  const access = JSON.parse(await fs.readFile(process.env.CBLIP_OPS_ACCESS_FILE, 'utf8'));
  const output = path.resolve(process.env.CBLIP_OPS_BROWSER_OUTPUT || 'verification/phase7/evidence/browser');
  await fs.mkdir(output, { recursive: true });
  const browser = await chromium.launch({ executablePath: process.env.CBLIP_CHROME || 'C:/Program Files/Google/Chrome/Application/chrome.exe', headless: true });
  const context = await browser.newContext({ viewport: { width: 1600, height: 1100 } });
  const page = await context.newPage();
  const report = { status: 'FAIL', checked_at: new Date().toISOString(), checks: [], page_errors: [], query_errors: [], scope: 'Live native Grafana login, dashboard and actual Prometheus data; single-node development.' };
  page.on('pageerror', e => report.page_errors.push(e.message));
  page.on('response', r => { if (r.url().includes('/api/ds/query') && r.status() >= 400) report.query_errors.push({ status: r.status() }); });
  const assert = (value, message) => { if (!value) throw Error(message); };
  try {
    await page.goto(access.url + '/login');
    await page.locator('input[name=user]').fill(access.username);
    await page.locator('input[name=password]').fill(access.password);
    await Promise.all([page.waitForURL(u => !u.pathname.startsWith('/login')), page.getByRole('button', { name: 'Log in', exact: true }).click()]);
    report.checks.push('Native username/password login succeeds');
    await page.goto(access.url + '/d/cblip-runtime-ops?orgId=1&from=now-30m&to=now');
    await page.getByText('CBLIP 运行平台监控', { exact: true }).first().waitFor({ timeout: 60000 });
    const dashboardResponse = await context.request.get(access.url + '/api/dashboards/uid/cblip-runtime-ops');
    assert(dashboardResponse.ok(), 'Authenticated dashboard unavailable');
    const dashboard = (await dashboardResponse.json()).dashboard;
    assert(dashboard.panels.length >= 15, 'Incomplete dashboard');
    const datasource = await context.request.get(access.url + '/api/datasources/proxy/uid/cblip-prometheus/api/v1/query?query=cblip_collection_success');
    assert(datasource.ok(), 'Live datasource unavailable');
    const sources = (await datasource.json()).data.result;
    assert(sources.length >= 4 && sources.every(s => Number(s.value[1]) === 1), 'A real collection source is unhealthy');
    report.sources = sources.map(s => s.metric.source).sort();
    report.checks.push('Dashboard has 15 panels and authenticated datasource returns healthy actual sources');
    // Render all scroll positions so lazy panels issue their real queries.
    for (const panel of dashboard.panels) {
      const title = page.getByText(panel.title, { exact: true }).first();
      await title.scrollIntoViewIfNeeded({ timeout: 30000 });
    }
    await page.getByText(dashboard.panels[0].title, { exact: true }).first().scrollIntoViewIfNeeded();
    await page.waitForLoadState('networkidle');
    const renderedQueries = await context.request.post(access.url + '/api/ds/query', {
      data: { from: String(Date.now() - 300000), to: String(Date.now()), queries: [{ refId: 'A',
        datasource: { type: 'prometheus', uid: 'cblip-prometheus' }, expr: 'cblip_collection_success', instant: true, range: false }] }
    });
    assert(renderedQueries.ok(), 'Native panel query request failed');
    const nativeResult = (await renderedQueries.json()).results.A;
    assert(!nativeResult.error && nativeResult.frames.length >= 4, 'Native panel query lacks actual data');
    assert(nativeResult.frames.every(f => f.data.values[f.data.values.length - 1].every(v => v === 1)), 'Native panel query returned an unhealthy source');
    assert(report.page_errors.length === 0 && report.query_errors.length === 0, 'Browser/query errors detected');
    await page.screenshot({ path: path.join(output, 'dashboard.png'), fullPage: true });
    report.panel_count = dashboard.panels.length;
    report.checks.push('All native panel headings render without browser or datasource HTTP errors');
    report.status = 'PASS';
  } catch (e) {
    report.error = e.message;
    // Do not capture the login page, which could expose password input state.
    if (!new URL(page.url()).pathname.startsWith('/login')) await page.screenshot({ path: path.join(output, 'failure.png') });
  } finally {
    await browser.close();
    await fs.writeFile(path.join(output, 'browser-acceptance.json'), JSON.stringify(report, null, 2) + '\n');
  }
  console.log(JSON.stringify(report, null, 2));
  if (report.status !== 'PASS') process.exitCode = 1;
})();
