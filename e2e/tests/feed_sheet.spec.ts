import { expect, test } from '@playwright/test';
import { colors, contrastRatio, login, overflows } from './helpers';

test.use({ viewport: { width: 390, height: 844 } });

test('feed menu opens breastfeed, bottle, and solids sheets cleanly', async ({ page }) => {
  await login(page, 'synth_parent');
  await page.locator('#feed-card .feed-launch').click();
  await page.getByRole('button', { name: 'Breastfeed' }).click();
  const breast = page.locator('#feed-breast');
  await expect(breast.getByRole('heading', { name: 'Breastfeed' })).toBeVisible();
  const header = breast.locator('.feed-title');
  const headerColors = await colors(header);
  expect(contrastRatio(headerColors.foreground, headerColors.background)).toBeGreaterThanOrEqual(
    4.5,
  );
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
  expect(contrastRatio(toggleColors.foreground, toggleColors.background)).toBeGreaterThanOrEqual(
    4.5,
  );
  await bottle.getByRole('radio', { name: 'formula' }).check();
  await bottle.getByRole('button', { name: /Amount/ }).click();
  await bottle.locator('input[name="volume"]').fill('80');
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
  const refreshed = page.waitForResponse(
    (response) => response.url().includes('/activity/partial/') && response.ok(),
  );
  await sheet.locator('#sleep-notes').fill('needs end time');
  await sheet.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Sleep');
  await refreshed;
  await expect(page.locator('#sleep-dialog')).toBeHidden();

  await page.locator('#sleep-card li', { hasText: 'needs end time' }).locator('a.act-line').first().click();
  await expect(sheet.getByRole('heading', { name: 'Sleep' })).toBeVisible();
  await expect(sheet.locator('[data-end-label]')).toHaveText('Add');
  await expect(sheet.getByRole('link', { name: 'History' })).toBeVisible();
  await sheet.locator('[data-toggle-picker="end"]').click();
  await sheet.locator('.wheel[data-picker="end"]').getByRole('button', { name: 'Today' }).click();
  await sheet.locator('[data-row-action="end"]').click();
  await sheet.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Sleep');
  await expect(
    page.locator('#sleep-card li', { hasText: 'needs end time' }).locator('.value').first(),
  ).toContainText('m');
});
