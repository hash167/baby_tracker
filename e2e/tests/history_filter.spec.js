const { expect, test } = require('@playwright/test');
const { login } = require('./helpers');

test.use({ viewport: { width: 390, height: 844 } });

test('the pump card opens history filtered to pumps', async ({ page }) => {
  await login(page, 'synth_parent');
  await page.locator('#diaper-card .diaper-launch').click();
  const diaper = page.locator('#diaper-sheet');
  await diaper.getByRole('button', { name: 'Wet' }).click();
  await diaper.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Wet diaper');

  await page.getByRole('button', { name: 'Add a pump' }).click();
  const pump = page.locator('#pump-sheet');
  await expect(pump.getByRole('heading', { name: 'Pump' })).toBeVisible();
  if (await pump.getByRole('button', { name: 'Pause' }).count()) {
    await pump.getByRole('button', { name: 'Pause' }).first().click();
    await expect(pump.getByRole('button', { name: 'Pause' })).toHaveCount(0);
  }
  await pump.locator('input[name="left_ml"]').fill('15');
  await pump.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Pump');

  await page.locator('#pump-card .card-foot a').click();
  await expect(page).toHaveURL(/kind=pump/);
  await expect(page.getByRole('heading', { name: 'History' })).toBeVisible();
  await expect(page.locator('.filter-chip')).toContainText('Pump');
  await expect(page.locator('#timeline')).toContainText('15 ml');
  await expect(page.locator('#timeline .diaper-label')).toHaveCount(0);

  await page.getByRole('link', { name: '7 days' }).click();
  await expect(page).toHaveURL(/kind=pump/);
  await expect(page.locator('#timeline .diaper-label')).toHaveCount(0);

  await page.locator('.filter-chip a').click();
  await expect(page.locator('.filter-chip')).toHaveCount(0);
  await expect(page.locator('#timeline .diaper-label').first()).toBeVisible();
});
