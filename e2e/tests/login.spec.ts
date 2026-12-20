import { expect, test } from '@playwright/test';

test('admin login page loads', async ({ page }) => {
  const response = await page.goto('/admin/login/');

  expect(response).not.toBeNull();
  expect(response!.ok()).toBeTruthy();
  await expect(page).toHaveTitle(/Log in/);
  await expect(page.locator('#login-form input[name="username"]')).toBeVisible();
  await expect(page.locator('#login-form input[name="password"]')).toBeVisible();
  await expect(page.locator('#login-form input[type="submit"]')).toHaveValue('Log in');
});

test('invite-only login page loads', async ({ page }) => {
  const response = await page.goto('/login/');

  expect(response).not.toBeNull();
  expect(response!.ok()).toBeTruthy();
  await expect(page).toHaveTitle(/Log in/);
  await expect(page.locator('input[name="username"]')).toBeVisible();
  await expect(page.locator('input[name="password"]')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Log in' })).toBeVisible();
});
