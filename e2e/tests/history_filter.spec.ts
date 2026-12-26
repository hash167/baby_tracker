import { expect, test } from '@playwright/test';
import { login } from './helpers';

test.use({ viewport: { width: 390, height: 844 } });

test('history type chips filter entries and preserve range selections', async ({ page }) => {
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

  await page.locator('.tabbar a', { hasText: 'History' }).click();
  const kinds = page.getByRole('navigation', { name: 'Entry type' });
  await expect(kinds.getByRole('link', { name: 'All', exact: true })).toHaveAttribute(
    'aria-current',
    'page',
  );

  await kinds.getByRole('link', { name: 'Pump', exact: true }).click();
  await expect(page).toHaveURL(/kind=pump/);
  await expect(page.getByRole('heading', { name: 'History' })).toBeVisible();
  await expect(kinds.getByRole('link', { name: 'Pump', exact: true })).toHaveAttribute(
    'aria-current',
    'page',
  );
  await expect(page.locator('#timeline')).toContainText('Pump');
  await expect(page.locator('#timeline .diaper-label')).toHaveCount(0);

  await page.getByRole('link', { name: '30 days' }).click();
  await expect(page).toHaveURL(/kind=pump/);
  await expect(page).toHaveURL(/range=30d/);
  await expect(page.locator('#timeline .diaper-label')).toHaveCount(0);

  await page.getByRole('link', { name: 'All time' }).click();
  await expect(page).toHaveURL(/range=all/);
  await expect(page).toHaveURL(/kind=pump/);

  await kinds.getByRole('link', { name: 'All', exact: true }).click();
  await expect(page).not.toHaveURL(/kind=/);
  await expect(kinds.getByRole('link', { name: 'All', exact: true })).toHaveAttribute(
    'aria-current',
    'page',
  );
  await expect(page.locator('#timeline .diaper-label').first()).toBeVisible();

  await page.locator('.tabbar a', { hasText: 'History' }).click();
  await expect(page).toHaveURL(/\/history\/?$/);
  await expect(kinds.getByRole('link', { name: 'All', exact: true })).toHaveAttribute(
    'aria-current',
    'page',
  );
});
