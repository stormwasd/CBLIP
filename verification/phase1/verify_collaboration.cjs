/* Real Jupyter RTC, two isolated browser sessions. Development identity only. */
const fs = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require('playwright');
const root = __dirname;
const runtime = path.join(root, '.runtime', 'collaboration');
const evidence = path.join(root, 'evidence');

(async () => {
  await fs.mkdir(evidence, { recursive: true });
  const auth = JSON.parse(await fs.readFile(path.join(runtime, 'auth.json'), 'utf8'));
  const browser = await chromium.launch({
    executablePath: process.env.CBLIP_CHROME || 'C:/Program Files/Google/Chrome/Application/chrome.exe',
    headless: true,
  });
  const report = { status: 'FAIL', scope: 'Real JupyterLab RTC with two isolated browser contexts sharing a local development token. Named-user SSO, revocation and project authorization NOT verified.', checks: [] };
  const contexts = [];
  try {
    const opts = { viewport: { width: 1200, height: 850 }, extraHTTPHeaders: { Authorization: 'token ' + auth.token } };
    const ca = await browser.newContext(opts), cb = await browser.newContext(opts);
    contexts.push(ca, cb);
    const a = await ca.newPage(), b = await cb.newPage();
    await Promise.all([a.goto('http://127.0.0.1:18767/lab/tree/collaboration.ipynb'), b.goto('http://127.0.0.1:18767/lab/tree/collaboration.ipynb')]);
    for (const p of [a, b]) {
      await p.locator('.jp-Notebook').waitFor({ timeout: 60000 });
      const news = p.getByRole('button', { name: 'No', exact: true });
      if (await news.isVisible()) await news.click();
      const kernelDialog = p.getByRole('dialog').filter({ hasText: 'Select Kernel' });
      if (await kernelDialog.isVisible()) {
        await kernelDialog.getByRole('combobox').selectOption({ label: 'No Kernel' });
        await kernelDialog.getByRole('button', { name: 'Select', exact: true }).click();
      }
      await p.locator('.jp-Notebook .jp-CodeCell').first().dblclick();
      await p.locator('.jp-Notebook .cm-content').first().waitFor({ timeout: 30000 });
    }
    report.checks.push({ name: 'Two independent browser contexts opened the same Notebook', status: 'PASS' });
    const editorA = a.locator('.jp-Notebook .cm-content').first();
    const editorB = b.locator('.jp-Notebook .cm-content').first();
    const suffix = Date.now().toString(36);
    const markerA = '# author-A-' + suffix, markerB = '# author-B-' + suffix;
    const start = Date.now();
    await editorA.click(); await editorA.press('Control+End'); await a.keyboard.insertText('\n' + markerA);
    await b.waitForFunction(marker => [...document.querySelectorAll('.jp-Notebook .cm-content')].some(e => e.textContent.includes(marker)), markerA, { timeout: 15000 });
    report.checks.push({ name: 'A edit propagated to B', status: 'PASS', elapsed_ms: Date.now() - start });
    await editorB.click(); await editorB.press('Control+End'); await b.keyboard.insertText('\n' + markerB);
    await a.waitForFunction(marker => [...document.querySelectorAll('.jp-Notebook .cm-content')].some(e => e.textContent.includes(marker)), markerB, { timeout: 15000 });
    report.checks.push({ name: 'B edit propagated to A', status: 'PASS' });
    const concurrentA = '# concurrent-A-' + suffix, concurrentB = '# concurrent-B-' + suffix;
    await Promise.all([editorA.press('Control+Home'), editorB.press('Control+End')]);
    await Promise.all([a.keyboard.insertText(concurrentA + '\n'), b.keyboard.insertText('\n' + concurrentB)]);
    for (const p of [a, b]) await p.waitForFunction(markers => {
      const text = [...document.querySelectorAll('.jp-Notebook .cm-content')].map(e => e.textContent).join('\n');
      return markers.every(m => text.includes(m));
    }, [concurrentA, concurrentB, markerA, markerB], { timeout: 15000 });
    const read = p => p.locator('.jp-Notebook .cm-content').first().innerText();
    const contentA = await read(a), contentB = await read(b);
    if (contentA !== contentB) throw Error('Concurrent document did not converge');
    report.checks.push({ name: 'Concurrent edits converged in both clients without losing either change', status: 'PASS' });
    await b.reload();
    await b.locator('.jp-Notebook .cm-content').first().waitFor({ timeout: 45000 });
    await b.waitForFunction(marker => document.querySelector('.jp-Notebook .cm-content')?.textContent.includes(marker), markerA, { timeout: 15000 });
    report.checks.push({ name: 'Client reconnect retained shared changes', status: 'PASS' });
    let saved = false;
    for (let i = 0; i < 30; i++) {
      const nb = JSON.parse(await fs.readFile(path.join(runtime, 'workspace', 'collaboration.ipynb'), 'utf8'));
      const source = nb.cells.map(c => Array.isArray(c.source) ? c.source.join('') : c.source).join('\n');
      if ([markerA, markerB, concurrentA, concurrentB].every(m => source.includes(m))) { saved = true; break; }
      await new Promise(resolve => setTimeout(resolve, 300));
    }
    if (!saved) throw Error('Shared edits were not persisted to Notebook');
    report.checks.push({ name: 'Server persisted both authors changes into the Notebook file', status: 'PASS' });
    await a.screenshot({ path: path.join(evidence, 'real-collaboration-a.png'), fullPage: true });
    await b.screenshot({ path: path.join(evidence, 'real-collaboration-b.png'), fullPage: true });
    report.status = 'PASS';
  } catch (error) {
    report.error = error.message;
    for (const [i, c] of contexts.entries()) {
      const pages = c.pages();
      if (pages[0]) {
        await pages[0].screenshot({ path: path.join(evidence, 'collaboration-failure-' + i + '.png'), fullPage: true }).catch(() => {});
        report['page_' + i] = (await pages[0].locator('body').innerText().catch(() => '')).slice(-1200);
      }
    }
  } finally {
    await browser.close();
    await fs.writeFile(path.join(evidence, 'collaboration-validation.json'), JSON.stringify(report, null, 2));
  }
  console.log(JSON.stringify(report, null, 2));
  if (report.status !== 'PASS') process.exitCode = 1;
})().catch(e => { console.error(e.message); process.exitCode = 1; });
