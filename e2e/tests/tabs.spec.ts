import { expect, test } from '@playwright/test';

test('app loads on the Activity tab and switches cleanly to History', async ({ page }) => {
  const response = await page.goto('/');

  expect(response).not.toBeNull();
  expect(response!.ok()).toBeTruthy();

  await expect(page).toHaveTitle(/Activity/);
  await expect(page.locator('#activity-tab')).toBeVisible();
  await expect(page.locator('#history-tab')).toHaveCount(0);

  const nav = page.getByRole('navigation', { name: 'Primary' });
  const activityTab = nav.getByRole('link', { name: 'Activity' });
  const historyTab = nav.getByRole('link', { name: 'History' });

  await expect(activityTab).toHaveAttribute('aria-current', 'page');
  await expect(historyTab).not.toHaveAttribute('aria-current', 'page');

  await historyTab.click();
  await expect(page).toHaveURL(/\/history\/$/);
  await expect(page).toHaveTitle(/History/);
  await expect(page.locator('#history-tab')).toBeVisible();
  await expect(page.locator('#activity-tab')).toHaveCount(0);
  await expect(historyTab).toHaveAttribute('aria-current', 'page');
  await expect(activityTab).not.toHaveAttribute('aria-current', 'page');

  await activityTab.click();
  await expect(page).toHaveURL(/\/$/);
  await expect(page.locator('#activity-tab')).toBeVisible();
  await expect(activityTab).toHaveAttribute('aria-current', 'page');
  await expect(historyTab).not.toHaveAttribute('aria-current', 'page');
});
