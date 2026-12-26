import { expect, test } from '@playwright/test';
import { colors, contrastRatio, login } from './helpers';

test.use({ viewport: { width: 390, height: 844 } });

test('activity home, diaper quick-add, summary sheet, and tabs', async ({ page }) => {
  await login(page, 'synth_parent');
  await expect(page.getByRole('heading', { name: 'Feed' })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Diaper' })).toBeVisible();
  const add = page.locator('#diaper-card .diaper-launch');
  const box = await add.boundingBox();
  expect(box).not.toBeNull();
  expect(box!.height).toBeGreaterThanOrEqual(44);

  await add.click();
  await expect(page.locator('#diaper-sheet')).toBeVisible();
  const when = page.locator('#diaper-sheet input[name="occurred_at"]');
  const notes = page.locator('#diaper-sheet textarea[name="notes"]');
  for (const field of [when, notes]) {
    const pair = await colors(field);
    expect(contrastRatio(pair.foreground, pair.background)).toBeGreaterThanOrEqual(4.5);
  }
  await page.locator('#diaper-sheet').getByRole('button', { name: 'Wet' }).click();
  await page.locator('#diaper-sheet').getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Wet diaper');
  await expect(
    page.locator('#activity .diaper-label', { hasText: /^Wet$/ }).first(),
  ).toBeVisible();

  await page.locator('#open-summary').click();
  const sheet = page.locator('#summary-sheet');
  await expect(sheet.getByRole('heading', { name: 'Summary' })).toBeVisible();
  await sheet.getByRole('link', { name: 'Last 24 hours' }).click();
  await expect(sheet.getByText('Breastfeed')).toBeVisible();
  await sheet.getByRole('button', { name: 'Close' }).click();

  const nav = page.getByRole('navigation', { name: 'Primary' });
  await nav.getByRole('link', { name: 'Trends' }).click();
  await expect(page.getByRole('heading', { name: 'Trends' })).toBeVisible();
  await nav.getByRole('link', { name: 'History' }).click();
  await expect(page.getByRole('heading', { name: 'Last 24 hours' })).toBeVisible();
  await expect(page.locator('.tabbar a')).toHaveCount(4);
  await expect(page.locator('.tabbar')).not.toContainText('Guides');
  await expect(page.locator('.tabbar svg')).toHaveCount(4);
  await nav.getByRole('link', { name: 'Account' }).click();
  await expect(page.getByRole('heading', { name: 'Account' })).toBeVisible();
  await nav.getByRole('link', { name: 'Activity' }).click();
  await expect(page.locator('#activity')).toBeVisible();
});
