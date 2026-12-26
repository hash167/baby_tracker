import { expect, test } from '@playwright/test';
import { login } from './helpers';

test.use({ viewport: { width: 390, height: 844 } });

test('pump sheet times sides, sums amounts, and edits', async ({ page }) => {
  await login(page, 'synth_parent');
  const before = await page.locator('#activity a.act-line').count();
  await page.getByRole('button', { name: 'Add a pump' }).click();
  const sheet = page.locator('#pump-sheet');
  await expect(sheet.getByRole('heading', { name: 'Pump' })).toBeVisible();
  const close = page.locator('#pump-dialog').getByRole('button', { name: 'Close' });
  const box = await close.boundingBox();
  expect(box).not.toBeNull();
  expect(Math.round(box!.width)).toBeGreaterThanOrEqual(44);
  expect(Math.round(box!.height)).toBeGreaterThanOrEqual(44);
  await close.click();
  await expect(page.locator('#pump-dialog')).toBeHidden();
  expect(await page.locator('#activity a.act-line').count()).toBe(before);

  await page.getByRole('button', { name: 'Add a pump' }).click();
  await expect(sheet.getByRole('heading', { name: 'Pump' })).toBeVisible();
  if (await sheet.getByRole('button', { name: 'Pause' }).count()) {
    await sheet.getByRole('button', { name: 'Pause' }).first().click();
    await expect(sheet.getByRole('button', { name: 'Pause' })).toHaveCount(0);
    await sheet.getByRole('button', { name: 'Save' }).click();
    await expect(page.locator('#pump-dialog')).toBeHidden();
    await page.getByRole('button', { name: 'Add a pump' }).click();
    await expect(sheet.getByRole('heading', { name: 'Pump' })).toBeVisible();
  }
  await sheet.getByRole('button', { name: 'Start Left' }).click();
  await expect(sheet.getByRole('button', { name: 'Pause' })).toBeVisible();
  await sheet.getByRole('button', { name: 'Start Right' }).click();
  await expect(sheet.locator('[data-side="right"]')).toContainText('Pause');
  await expect(sheet.locator('[data-side="left"]')).toContainText('Start Left');
  await close.click();
  await expect(page.locator('#pump-dialog')).toBeHidden();
  await expect(page.locator('#pump-card')).toContainText('Pumping');

  await page.locator('#pump-card button.hero-pump').click();
  await expect(sheet.locator('[data-side="right"]')).toContainText('Pause');
  await sheet.locator('input[name="left_ml"]').fill('30');
  await sheet.locator('input[name="right_ml"]').fill('50');
  await expect(sheet.locator('#pump-ml-total')).toContainText('80');
  await sheet.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Pump');
  await expect(page.locator('#pump-card')).toContainText('80 mL');

  await page.locator('#pump-card a.act-line').first().click();
  await expect(sheet.getByRole('heading', { name: 'Pump' })).toBeVisible();
  await sheet.locator('input[name="left_ml"]').fill('20');
  await sheet.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Pump');
  await expect(page.locator('#pump-card')).toContainText('70 mL');
});
