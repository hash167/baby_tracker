const { expect, test } = require('@playwright/test');
const { login } = require('./helpers');

test.use({ viewport: { width: 390, height: 844 } });

async function openDiaper(page) {
  await page.locator('#diaper-card .diaper-launch').click();
  await expect(page.locator('#diaper-sheet')).toBeVisible();
}

test('diaper save confirms, can be undone, and a failed save can be retried', async ({ page }) => {
  await login(page, 'synth_parent');
  await page.goto('/timeline/');
  await expect(page.getByRole('heading', { name: 'History' })).toBeVisible();
  await expect(page.locator('form[action*="diapers"]')).toHaveCount(0);
  await expect(page.locator('textarea[name="notes"]')).toHaveCount(0);
  await expect(page.locator('input[name="occurred_at"]')).toHaveCount(0);

  await page.goto('/');
  await openDiaper(page);
  const sheet = page.locator('#diaper-sheet');
  const when = sheet.locator('input[name="occurred_at"]');
  const notes = sheet.locator('textarea[name="notes"]');
  await expect(when).toBeVisible();
  await expect(notes).toBeVisible();

  await sheet.getByRole('button', { name: 'Wet' }).click();
  await sheet.getByRole('button', { name: 'Save' }).click();
  const toast = page.locator('#log-toast');
  await expect(toast).toContainText('Saved Wet diaper');
  await expect(toast).toContainText('Today');
  await expect(page.locator('#activity .diaper-label', { hasText: /^Wet$/ }).first()).toBeVisible();

  await toast.getByRole('button', { name: 'Undo' }).click();
  await expect(toast).toContainText('Removed');
  await page.waitForLoadState('networkidle');

  await openDiaper(page);
  await page.evaluate(async () => {
    if (!navigator.serviceWorker) return;
    const registrations = await navigator.serviceWorker.getRegistrations();
    await Promise.all(registrations.map((registration) => registration.unregister()));
  });
  await page.route('**/diapers/', (route) => {
    if (route.request().method() === 'POST') {
      return route.fulfill({ status: 500, contentType: 'text/plain', body: 'unavailable' });
    }
    return route.continue();
  });
  await page.locator('#diaper-sheet').getByRole('button', { name: 'Dirty' }).click();
  await page.locator('#diaper-sheet').getByRole('button', { name: 'Save' }).click({ noWaitAfter: true });
  await expect(page.locator('#save-banner')).toBeVisible();
  await expect(page.locator('#save-banner-text')).toHaveText('Not saved');
  await page.unroute('**/diapers/');
  await page.locator('#save-banner').getByRole('button', { name: 'Retry' }).click({ noWaitAfter: true });
  await expect(page.locator('#log-toast')).toContainText('Saved Dirty diaper');
});

test('wet and dirty diapers show their labels and dates', async ({ page }) => {
  await login(page, 'synth_parent');
  await openDiaper(page);
  await page.locator('#diaper-sheet').getByRole('button', { name: 'Wet' }).click();
  await page.locator('#diaper-sheet').getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Wet diaper');
  const activity = page.locator('#activity');
  await expect(activity.locator('.diaper-label', { hasText: /^Wet$/ }).first()).toBeVisible();
  await page.waitForLoadState('networkidle');

  await openDiaper(page);
  const dirty = page.locator('#diaper-sheet');
  await dirty.getByRole('button', { name: 'Dirty' }).click();
  await expect(dirty.locator('#texture-color')).toBeVisible();
  await dirty.locator('label.texture-chip', { hasText: 'Mushy' }).click();
  await dirty.locator('label.color-swatch', { hasText: 'Brown' }).click();
  await expect(dirty.getByRole('radio', { name: 'Mushy' })).toBeChecked();
  await expect(dirty.getByRole('radio', { name: 'Brown' })).toBeChecked();
  await dirty.getByRole('button', { name: 'Save' }).click();
  await expect(activity.locator('.diaper-label', { hasText: /^Dirty$/ }).first()).toBeVisible();
  await expect(activity.locator('#diaper-card')).toContainText('Mushy');
  await expect(activity.locator('#diaper-card')).toContainText('Brown');
  await page.goto('/timeline/?range=48h');
  await expect(page.locator('.diaper-detail', { hasText: 'Mushy' })).toBeVisible();
  await expect(page.locator('.diaper-detail', { hasText: 'Brown' })).toBeVisible();
  await page.goto('/');

  const before = await page.locator('#activity a.act-line').count();
  await openDiaper(page);
  const closer = page.locator('#diaper-dialog').getByRole('button', { name: 'Close' });
  await expect(closer).toBeVisible();
  const box = await closer.boundingBox();
  expect(box.width).toBeGreaterThanOrEqual(44);
  expect(box.height).toBeGreaterThanOrEqual(44);
  await closer.click();
  await expect(page.locator('#diaper-dialog')).toBeHidden();
  expect(await page.locator('#activity a.act-line').count()).toBe(before);

  await activity.locator('#diaper-card a.act-line').first().click();
  const editing = page.locator('#diaper-sheet');
  await expect(editing.getByRole('button', { name: 'Dirty' })).toHaveAttribute('aria-pressed', 'true');
  await editing.getByRole('button', { name: 'Dry' }).click();
  await editing.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Dry diaper');
  await expect(activity.locator('.diaper-label', { hasText: /^Dry$/ }).first()).toBeVisible();

  await page.goto('/timeline/?range=48h');
  await expect(page.locator('.event-time', { hasText: 'Today' }).first()).toBeVisible();
  await expect(page.locator('.day-header', { hasText: 'Today,' }).first()).toBeVisible();
});
