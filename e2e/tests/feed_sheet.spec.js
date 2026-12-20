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

async function overflows(page) {
  return page.evaluate(() => {
    return [...document.querySelectorAll('input, textarea, select')].filter((el) => {
      const card = el.closest('.card, .act-card, .sleep-sheet, .feed-sheet, .quick-panel');
      if (!card || el.offsetParent === null) return false;
      return el.getBoundingClientRect().width > card.getBoundingClientRect().width + 1;
    }).map((el) => el.name || el.id || el.type);
  });
}

test.use({ viewport: { width: 390, height: 844 } });

test('feed menu, breast timer, bottle amount, and solids', async ({ page }) => {
  await login(page, 'synth_parent');
  await page.locator('#feed-card .feed-launch').click();
  const menu = page.locator('#feed-menu');
  await expect(menu.getByRole('button', { name: 'Breastfeed' })).toBeVisible();
  await expect(menu.getByRole('button', { name: 'Bottle Feed' })).toBeVisible();
  await expect(menu.getByRole('button', { name: 'Solids' })).toBeVisible();
  await expect(menu.getByRole('button', { name: 'Combo Feed' })).toBeVisible();
  const title = menu.locator('.feed-title');
  const pair = await colors(title);
  expect(contrastRatio(pair.foreground, pair.background)).toBeGreaterThanOrEqual(4.5);
  await page.screenshot({ path: '/opt/cursor/artifacts/feed-menu.png' });

  await menu.getByRole('button', { name: 'Breastfeed' }).click();
  const breast = page.locator('#feed-breast');
  await expect(breast.getByRole('heading', { name: 'Breastfeed' })).toBeVisible();
  const header = breast.locator('.feed-title');
  const headerColors = await colors(header);
  expect(contrastRatio(headerColors.foreground, headerColors.background)).toBeGreaterThanOrEqual(4.5);
  await page.screenshot({ path: '/opt/cursor/artifacts/breastfeed-sheet.png' });
  const leftPill = breast.locator('[data-side="left"] .side-pill');
  await expect(leftPill).toBeVisible();
  if ((await leftPill.innerText()).includes('Pause')) {
    await leftPill.click();
    await expect(breast.getByRole('button', { name: 'Start Left' })).toBeVisible();
  }
  await breast.getByRole('button', { name: 'Start Left' }).click();
  await expect(breast.getByRole('button', { name: 'Pause' })).toBeVisible();
  await breast.getByRole('button', { name: 'Start Right' }).click();
  await expect(breast.locator('[data-side="right"]')).toContainText('Pause');
  await expect(breast.locator('[data-side="left"]')).toContainText('Start Left');
  await breast.getByRole('button', { name: 'Pause' }).click();
  await expect(breast.getByRole('button', { name: 'Start Right' })).toBeVisible();
  await breast.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Breastfeed');
  await expect(page.locator('#feed-card')).not.toContainText('Feeding');

  await page.locator('#feed-card .feed-launch').click();
  await page.getByRole('button', { name: 'Bottle Feed' }).click();
  const bottle = page.locator('#feed-bottle');
  await expect(bottle.getByRole('heading', { name: 'Bottle Feed' })).toBeVisible();
  await expect(bottle.locator('[data-show-amount] .btn-primary')).toHaveText('Add');
  const toggle = bottle.locator('.bottle-toggle span', { hasText: 'formula' });
  const toggleColors = await colors(toggle);
  expect(contrastRatio(toggleColors.foreground, toggleColors.background)).toBeGreaterThanOrEqual(4.5);
  await bottle.getByRole('radio', { name: 'formula' }).check();
  await bottle.getByRole('button', { name: /Amount/ }).click();
  await bottle.locator('input[name="volume"]').fill('80');
  await page.screenshot({ path: '/opt/cursor/artifacts/bottle-sheet.png' });
  await bottle.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Bottle');
  await expect(page.locator('#feed-dialog')).toBeHidden();

  await page.locator('#feed-card .feed-launch').click();
  await page.getByRole('button', { name: 'Bottle Feed' }).click();
  await expect(page.locator('#feed-bottle')).toContainText('Use last amount: 80 mL?');
  await expect(page.locator('#feed-bottle [data-use-last]')).toHaveClass(/btn-secondary/);
  await page.getByRole('button', { name: 'Yes' }).click();
  await expect(page.locator('#feed-bottle input[name="volume"]')).toHaveValue('80');
  await page.locator('#feed-bottle').getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Bottle');
  await expect(page.locator('#feed-dialog')).toBeHidden();

  await page.locator('#feed-card .feed-launch').click();
  await page.getByRole('button', { name: 'Solids' }).click();
  await page.locator('#feed-solids textarea[name="foods"]').fill('peas');
  await page.locator('#feed-solids').getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Solids');
  await expect(page.locator('#feed-card')).toContainText('peas');

  await page.locator('#diaper-card .diaper-launch').click();
  await expect(page.locator('#diaper-sheet')).toBeVisible();
  expect(await overflows(page)).toEqual([]);
});

test('breastfeed minutes and seconds edit in place and save', async ({ page }) => {
  await login(page, 'synth_parent');
  const manifest = await page.request.get('/manifest.webmanifest');
  expect(manifest.ok()).toBeTruthy();
  expect((await manifest.json()).start_url).toBe('/');

  await page.locator('#feed-card .feed-launch').click();
  await page.getByRole('button', { name: 'Breastfeed' }).click();
  const breast = page.locator('#feed-breast');
  await expect(breast.getByRole('heading', { name: 'Breastfeed' })).toBeVisible();
  await expect(breast.locator('[data-edit-minutes], .minute-entry, .pencil')).toHaveCount(0);
  const pause = breast.getByRole('button', { name: 'Pause' });
  if (await pause.count()) {
    await pause.click();
    await expect(breast.getByRole('button', { name: 'Start Left' })).toBeVisible();
  }

  const leftMinutes = breast.getByLabel('Left minutes');
  const leftSeconds = breast.getByLabel('Left seconds');
  await leftMinutes.click();
  await expect(leftMinutes).toBeFocused();
  await leftMinutes.fill('2');
  await leftSeconds.fill('15');
  await breast.getByLabel('Right minutes').fill('1');
  await breast.getByLabel('Right seconds').fill('5');
  await expect(breast.locator('#feed-total')).toContainText('3');
  await expect(breast.locator('[data-total-seconds]')).toHaveText('20');
  await breast.locator('#breast-notes').fill('inline clock');
  await breast.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Breastfeed');
  await expect(page.locator('#feed-dialog')).toBeHidden();

  await page.locator('#feed-card a.act-line', { hasText: '3m 20s' }).first().click();
  await expect(breast.getByRole('heading', { name: 'Breastfeed' })).toBeVisible();
  await expect(breast.getByLabel('Left minutes')).toHaveValue('2');
  await expect(breast.getByLabel('Left seconds')).toHaveValue('15');
  await expect(breast.getByLabel('Right minutes')).toHaveValue('1');
  await expect(breast.getByLabel('Right seconds')).toHaveValue('5');
  await breast.getByLabel('Left seconds').fill('40');
  await expect(breast.locator('[data-total-seconds]')).toHaveText('45');
  await breast.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Breastfeed');

  await page.locator('#feed-card a.act-line', { hasText: '3m 45s' }).first().click();
  await expect(breast.getByLabel('Left seconds')).toHaveValue('40');
  await expect(breast.getByLabel('Right seconds')).toHaveValue('5');
});

test('a saved sleep opens the sheet so an end time can be added', async ({ page }) => {
  await login(page, 'synth_parent');
  await page.getByRole('button', { name: 'Add sleep' }).click();
  const sheet = page.locator('#sleep-sheet');
  const stop = sheet.getByRole('button', { name: 'Stop Timer' });
  if (await stop.count()) {
    await stop.click();
    await sheet.getByRole('button', { name: 'Save' }).click();
    await page.getByRole('button', { name: 'Add sleep' }).click();
  }
  const refreshed = page.waitForResponse((response) => (
    response.url().includes('/activity/partial/') && response.ok()
  ));
  await sheet.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Sleep');
  await refreshed;
  await expect(page.locator('#sleep-dialog')).toBeHidden();

  await page.locator('#sleep-card a.act-line').first().click();
  await expect(sheet.getByRole('heading', { name: 'Sleep' })).toBeVisible();
  await expect(sheet.locator('[data-end-label]')).toHaveText('Add');
  await expect(sheet.getByRole('link', { name: 'History' })).toBeVisible();
  await page.screenshot({ path: '/opt/cursor/artifacts/sleep-edit-sheet.png' });
  await sheet.locator('[data-toggle-picker="end"]').click();
  await sheet.locator('.wheel[data-picker="end"]').getByRole('button', { name: 'Today' }).click();
  await sheet.locator('[data-row-action="end"]').click();
  await sheet.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Sleep');
  await expect(page.locator('#sleep-card .value').first()).toContainText('m');

  await page.goto('/timeline/');
  const edit = page.locator('a[href*="/edit/"]').first();
  if (await edit.count()) {
    const href = await edit.getAttribute('href');
    await page.goto(href);
    const wide = await overflows(page);
    expect(wide).toEqual([]);
  }
});
