import { expect, test, type Page } from '@playwright/test';
import { colors, contrastRatio, login } from './helpers';

async function clockSeconds(page: Page): Promise<number> {
  const text = await page.locator('#sleep-clock').innerText();
  const match = text.match(/(\d+)\s*H\s+(\d+)\s*M\s+(\d+)\s*S/);
  expect(match).toBeTruthy();
  return Number(match![1]) * 3600 + Number(match![2]) * 60 + Number(match![3]);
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

  await sheet.getByRole('button', { name: 'Start Time' }).click();
  const earlier = sheet
    .locator('[data-picker="start"] [data-part="day"] button')
    .filter({ hasNotText: 'Today' })
    .first();
  const pair = await colors(earlier);
  expect(contrastRatio(pair.foreground, pair.background)).toBeGreaterThanOrEqual(4.5);
  await earlier.click();
  await expect.poll(() => clockSeconds(page)).toBeGreaterThan(12 * 3600);
  await sheet.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Sleep');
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
});

test('a manual nap uses the start and end pickers and can be undone', async ({ page }) => {
  await login(page, 'synth_parent');
  await page.getByRole('button', { name: 'Add sleep' }).click();
  const sheet = page.locator('#sleep-sheet');
  await expect(sheet.getByRole('button', { name: /Timer/ })).toBeVisible();
  const stop = sheet.getByRole('button', { name: 'Stop Timer' });
  if (await stop.count()) {
    await stop.click();
    await expect(sheet.locator('[data-end-label]')).not.toHaveText('Add');
    await sheet.getByRole('button', { name: 'Save' }).click();
    await expect(page.locator('#log-toast')).toContainText('Saved Sleep');
    await page.getByRole('button', { name: 'Add sleep' }).click();
    await expect(sheet.getByRole('button', { name: 'Start Timer' })).toBeVisible();
  }
  await sheet.locator('[data-toggle-picker="start"]').click();
  await expect(
    sheet.locator('.wheel[data-picker="start"] button', { hasText: 'Today' }),
  ).toBeVisible();
  await sheet.locator('[data-row-action="start"]').click();
  await sheet.locator('[data-toggle-picker="end"]').click();
  await expect(sheet.locator('.wheel[data-picker="end"]')).toBeVisible();
  await sheet.locator('.wheel[data-picker="end"]').getByRole('button', { name: 'Today' }).click();
  await sheet.locator('#sleep-notes').fill('Quiet nap');
  await sheet.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Sleep');
  await expect(page.locator('#sleep-card')).toContainText('Quiet nap');
  await page.locator('#log-toast').getByRole('button', { name: 'Undo' }).click();
  await expect(page.locator('#log-toast')).toContainText('Removed');
});
