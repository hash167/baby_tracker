import { expect, test } from '@playwright/test';
import { login } from './helpers';

test('admin login page loads', async ({ page }) => {
  const response = await page.goto('/admin/login/');

  expect(response).not.toBeNull();
  expect(response!.ok()).toBeTruthy();
  await expect(page).toHaveTitle(/Log in/);
  await expect(page.locator('#login-form input[name="username"]')).toBeVisible();
  await expect(page.locator('#login-form input[name="password"]')).toBeVisible();
  await expect(page.locator('#login-form input[type="submit"]')).toHaveValue('Log in');
});

test('invite-only login page loads and logout returns to it', async ({ page }) => {
  const response = await page.goto('/login/');

  expect(response).not.toBeNull();
  expect(response!.ok()).toBeTruthy();
  await expect(page).toHaveTitle(/Log in/);
  await expect(page.locator('input[name="username"]')).toBeVisible();
  await expect(page.locator('input[name="password"]')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Log in' })).toBeVisible();

  await login(page, 'synth_parent');
  await page.goto('/sessions/');
  await page.getByRole('button', { name: 'Log out' }).click();
  await expect(page.getByRole('heading', { name: 'Log in' })).toBeVisible();
  await page.goto('/timeline/');
  await expect(page.getByRole('heading', { name: 'Log in' })).toBeVisible();
});

test('signup is closed', async ({ page }) => {
  const response = await page.goto('/signup/');
  expect(response).not.toBeNull();
  expect(response!.status()).toBe(404);
});
