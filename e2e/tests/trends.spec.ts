import { expect, test } from '@playwright/test';
import { colors, contrastRatio, login } from './helpers';

test.use({ viewport: { width: 390, height: 844 } });

test('trends range buttons and stats meet contrast', async ({ page }) => {
  await login(page, 'synth_parent');
  await page.goto('/trends/');
  await expect(page.locator('.stat-label', { hasText: 'Diapers/day' })).toBeVisible();
  const selected = page.getByRole('link', { name: '7 days' });
  const unselected = page.getByRole('link', { name: '14 days' });
  const label = page.locator('.stat-label', { hasText: 'Diapers/day' });
  for (const item of [selected, unselected, label]) {
    const pair = await colors(item);
    expect(contrastRatio(pair.foreground, pair.background)).toBeGreaterThanOrEqual(4.5);
  }
});

test('trends opens and switches ranges', async ({ page }) => {
  await login(page, 'synth_parent');
  await page.getByRole('navigation', { name: 'Primary' }).getByRole('link', { name: 'Trends' }).click();
  await expect(page.getByRole('heading', { name: 'Last 7 days' })).toBeVisible();
  await expect(page.getByRole('table').first()).toBeVisible();

  const month = page.getByRole('link', { name: '30 days' });
  const box = await month.boundingBox();
  expect(box).not.toBeNull();
  expect(box!.height).toBeGreaterThanOrEqual(44);
  await month.click();
  await expect(page.getByRole('heading', { name: 'Last 30 days' })).toBeVisible();
  await expect(page.getByRole('table').first()).toBeVisible();

  await page.getByRole('link', { name: '14 days' }).click();
  await expect(page.getByRole('heading', { name: 'Last 14 days' })).toBeVisible();
});
