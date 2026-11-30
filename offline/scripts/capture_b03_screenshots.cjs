// Capture the actual simulator, evaluator, and live model workbench pages.
const { chromium } = require('playwright-core');
const path = require('node:path');

async function main() {
  const [executablePath, outputDir, simulatorUrl, scoreUrl, workbenchUrl] = process.argv.slice(2);
  const browser = await chromium.launch({ executablePath, args: ['--no-sandbox', '--no-proxy-server'] });
  try {
    const page = await browser.newPage({ viewport: { width: 1470, height: 1020 }, deviceScaleFactor: 1.5 });
    if (scoreUrl !== '-') {
      await page.goto(scoreUrl, { waitUntil: 'networkidle', timeout: 20000 });
      await page.getByText('七项指标', { exact: true }).first().click();
      await page.locator('main#view').getByText('业务保障', { exact: false }).first().waitFor({ timeout: 12000 });
      await page.screenshot({ path: path.join(outputDir, 'official_reference.png') });
    }
    if (simulatorUrl !== '-') {
      await page.goto(simulatorUrl, { waitUntil: 'domcontentloaded', timeout: 20000 });
      await page.waitForTimeout(3000);
      if (!(await page.locator('body').innerText()).trim()) throw new Error('Empty simulator view');
      await page.screenshot({ path: path.join(outputDir, 'official_topology.png') });
    }
    if (workbenchUrl !== '-') {
      await page.goto(workbenchUrl, { waitUntil: 'networkidle', timeout: 20000 });
      await page.locator('#modeLlmBtn').click();
      await page.getByText('开始同题实机对决', { exact: false }).first().click();
      await page.locator('#llmDuelGrid .duel-card.highlight-llm .duel-metrics').waitFor({ timeout: 45000 });
      if (!(await page.locator('#llmDuelGrid .duel-card.highlight-llm').innerText()).includes('独立核验')) {
        throw new Error('Live duel did not produce an evaluated model result');
      }
      await page.screenshot({ path: path.join(outputDir, 'workbench_duel.png') });
    }
  } finally {
    await browser.close();
  }
}

main().catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
