const { expect, test } = require('@playwright/test');
const { login } = require('./helpers');

function contrastRatio(foreground, background) {
  const channel = (value) => {
    const scaled = value / 255;
    return scaled <= 0.03928 ? scaled / 12.92 : ((scaled + 0.055) / 1.055) ** 2.4;
  };
  const lum = (rgb) => 0.2126 * channel(rgb[0]) + 0.7152 * channel(rgb[1]) + 0.0722 * channel(rgb[2]);
  const lighter = Math.max(lum(foreground), lum(background));
  const darker = Math.min(lum(foreground), lum(background));
  return (lighter + 0.05) / (darker + 0.05);
}

async function colors(locator) {
  return locator.evaluate((el) => {
    const parse = (value) => {
      const match = value.match(/rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?\)/);
      if (!match) return null;
      return {
        rgb: [Number(match[1]), Number(match[2]), Number(match[3])],
        alpha: match[4] === undefined ? 1 : Number(match[4]),
      };
    };
    let node = el;
    let background = null;
    while (node) {
      const parsed = parse(getComputedStyle(node).backgroundColor);
      if (parsed && parsed.alpha > 0.9) {
        background = parsed.rgb;
        break;
      }
      node = node.parentElement;
    }
    return {
      foreground: parse(getComputedStyle(el).color).rgb,
      background,
    };
  });
}

async function clockSeconds(page) {
  const text = await page.locator('#sleep-clock').innerText();
  const match = text.match(/(\d+)\s*H\s+(\d+)\s*M\s+(\d+)\s*S/);
  expect(match).toBeTruthy();
  return Number(match[1]) * 3600 + Number(match[2]) * 60 + Number(match[3]);
}

test.use({ viewport: { width: 390, height: 844 } });

test('sleep sheet times a nap and can be closed without stopping it', async ({ page }) => {
  await login(page, 'synth_parent');
  await page.getByRole('button', { name: 'Add sleep' }).click();
  const sheet = page.locator('#sleep-sheet');
  await expect(sheet.getByRole('heading', { name: 'Sleep' })).toBeVisible();
  const already = sheet.getByRole('button', { name: 'Stop Timer' });
  if (await already.count()) {
    await already.click();
    await sheet.getByRole('button', { name: 'Save' }).click();
    await expect(page.locator('#log-toast')).toContainText('Saved Sleep');
    await page.getByRole('button', { name: 'Add sleep' }).click();
    await expect(sheet.getByRole('heading', { name: 'Sleep' })).toBeVisible();
  }
  const header = sheet.locator('.sleep-title');
  const body = sheet.locator('.sleep-total-label');
  const start = sheet.getByRole('button', { name: 'Start Timer' });
  const notes = sheet.locator('#sleep-notes');
  for (const field of [header, body, start, notes]) {
    const pair = await colors(field);
    expect(contrastRatio(pair.foreground, pair.background)).toBeGreaterThanOrEqual(4.5);
  }

  await start.click();
  await expect(sheet.getByRole('button', { name: 'Stop Timer' })).toBeVisible();
  const before = await clockSeconds(page);
  await expect.poll(() => clockSeconds(page), { timeout: 4000 }).toBeGreaterThan(before);
  await page.screenshot({ path: '/opt/cursor/artifacts/sleep-sheet.png' });

  await sheet.getByRole('button', { name: 'Start Time' }).click();
  const earlier = sheet.locator('[data-picker="start"] [data-part="day"] button').filter({ hasNotText: 'Today' }).first();
  const pair = await colors(earlier);
  expect(contrastRatio(pair.foreground, pair.background)).toBeGreaterThanOrEqual(4.5);
  const revised = page.waitForResponse((response) => (
    response.url().includes('/sleeps/') && response.request().method() === 'POST'
  ));
  await earlier.click();
  await revised;
  await expect.poll(() => clockSeconds(page)).toBeGreaterThan(12 * 3600);

  await sheet.getByRole('button', { name: 'Close' }).click();
  await expect(page.locator('#sleep-dialog')).toBeHidden();
  await expect(page.locator('#sleep-card button.hero-sleep')).toContainText('Sleeping since');
  await page.waitForLoadState('networkidle');

  await page.locator('#sleep-card .sleep-launch').click();
  await expect(sheet.getByRole('button', { name: 'Stop Timer' })).toBeVisible();
  await expect.poll(() => clockSeconds(page)).toBeGreaterThan(12 * 3600);
  await sheet.getByRole('button', { name: 'Stop Timer' }).click();
  await expect(sheet.locator('[data-end-label]')).not.toHaveText('Add');
  await sheet.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Sleep');
  await expect(page.locator('#sleep-dialog')).toBeHidden();
  await expect(page.locator('#sleep-card')).not.toContainText('Sleeping since');
  await page.getByRole('button', { name: 'Undo' }).click();
  await expect(page.locator('#log-toast')).toContainText('Removed');
});

test('a manual nap uses the start and end pickers', async ({ page }) => {
  await login(page, 'synth_parent');
  await page.getByRole('button', { name: 'Add sleep' }).click();
  const sheet = page.locator('#sleep-sheet');
  await expect(sheet.getByRole('button', { name: /Timer/ })).toBeVisible();
  const stop = sheet.getByRole('button', { name: 'Stop Timer' });
  if (await stop.count()) {
    await stop.click();
    await sheet.getByRole('button', { name: 'Save' }).click();
    await expect(page.locator('#log-toast')).toContainText('Saved Sleep');
    await page.getByRole('button', { name: 'Add sleep' }).click();
    await expect(sheet.getByRole('button', { name: 'Start Timer' })).toBeVisible();
  }
  await sheet.locator('[data-toggle-picker="start"]').click();
  await expect(sheet.locator('.wheel[data-picker="start"] button', { hasText: 'Today' })).toBeVisible();
  await sheet.locator('[data-row-action="start"]').click();
  await sheet.locator('[data-toggle-picker="end"]').click();
  await expect(sheet.locator('.wheel[data-picker="end"]')).toBeVisible();
  await sheet.locator('.wheel[data-picker="end"]').getByRole('button', { name: 'Today' }).click();
  await sheet.locator('#sleep-notes').fill('Quiet nap');
  await sheet.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Sleep');
  await expect(page.locator('#sleep-card')).toContainText('Quiet nap');
});
