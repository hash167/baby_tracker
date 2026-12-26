import fs from 'node:fs';
import { expect, test } from '@playwright/test';
import { login } from './helpers';

test('account page downloads a Nara CSV', async ({ page }) => {
  await login(page, 'synth_parent');
  await page.goto('/sessions/');
  await expect(page.getByRole('heading', { name: 'Export data' })).toBeVisible();
  const [download] = await Promise.all([
    page.waitForEvent('download'),
    page.getByRole('link', { name: 'Export CSV (Nara format)' }).click(),
  ]);
  expect(download.suggestedFilename()).toMatch(
    /^baby-tracker-export-\d{4}-\d{2}-\d{2}\.csv$/,
  );
  const filePath = await download.path();
  expect(filePath).not.toBeNull();
  const text = fs.readFileSync(filePath!, 'utf8');
  const header = text.split('\n')[0];
  expect(header).toContain('Type');
  expect(header).toContain('_activityKey');
  expect(header).toContain('[Baby First] Baby First');
  expect(header).toContain('[Diaper] Dirty Texture');
  expect(text).toContain('Profile');
});
