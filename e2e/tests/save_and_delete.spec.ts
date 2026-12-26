import { expect, test } from '@playwright/test';
import { login } from './helpers';

test.use({ viewport: { width: 390, height: 844 } });

test('save keeps sleep, breast, and pump timers running', async ({ page }) => {
  await login(page, 'synth_parent');

  await page.getByRole('button', { name: 'Add sleep' }).click();
  const sleep = page.locator('#sleep-sheet');
  const existingStop = sleep.getByRole('button', { name: 'Stop Timer' });
  if (await existingStop.count()) {
    await existingStop.click();
    await sleep.getByRole('button', { name: 'Save' }).click();
    await expect(page.locator('#log-toast')).toContainText('Saved Sleep');
    await page.getByRole('button', { name: 'Add sleep' }).click();
  }
  await sleep.getByRole('button', { name: 'Start Timer' }).click();
  await expect(sleep.getByRole('button', { name: 'Stop Timer' })).toBeVisible();
  await sleep.locator('#sleep-notes').fill('still asleep');
  await sleep.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Sleep');
  await expect(page.locator('#sleep-dialog')).toBeHidden();
  await expect(page.locator('#sleep-card')).toContainText('Sleeping since');
  await page.locator('#sleep-card button.hero-sleep').click();
  await expect(sleep.getByRole('button', { name: 'Stop Timer' })).toBeVisible();
  await expect(sleep.locator('#sleep-notes')).toHaveValue('still asleep');
  await sleep.getByRole('button', { name: 'Stop Timer' }).click();
  await expect(sleep.locator('[data-end-label]')).not.toHaveText('Add');
  await sleep.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#sleep-dialog')).toBeHidden();
  await expect(page.locator('#sleep-card')).not.toContainText('Sleeping since');

  await page.locator('#feed-card .feed-launch').click();
  await page.getByRole('button', { name: 'Breastfeed' }).click();
  const breast = page.locator('#feed-breast');
  const leftPill = breast.locator('[data-side="left"] .side-pill');
  if ((await leftPill.innerText()).includes('Pause')) {
    await leftPill.click();
    await expect(breast.getByRole('button', { name: 'Start Left' })).toBeVisible();
    await breast.getByRole('button', { name: 'Save' }).click();
    await expect(page.locator('#feed-dialog')).toBeHidden();
    await page.locator('#feed-card .feed-launch').click();
    await page.getByRole('button', { name: 'Breastfeed' }).click();
    await expect(breast.getByRole('heading', { name: 'Breastfeed' })).toBeVisible();
  }
  await breast.getByRole('button', { name: 'Start Left' }).click();
  await expect(breast.getByRole('button', { name: 'Pause' })).toBeVisible();
  const seconds = breast.locator('[data-seconds="left"]');
  await expect(seconds).toBeVisible();
  await expect(breast.locator('[data-clock="left"]')).toContainText('S');
  await expect(breast.locator('#feed-total')).toContainText('S');
  const first = Number(await seconds.inputValue());
  await expect
    .poll(async () => Number(await seconds.inputValue()), { timeout: 4000 })
    .not.toBe(first);
  await breast.locator('#breast-notes').fill('still feeding');
  await breast.getByRole('button', { name: 'Save' }).click();
  await expect(breast.getByRole('button', { name: 'Pause' })).toBeVisible();
  await expect(breast.locator('#breast-notes')).toHaveValue('still feeding');
  await page.locator('#feed-dialog').getByRole('button', { name: 'Close' }).click();
  await expect(page.locator('#feed-dialog')).toBeHidden();
  await expect(page.locator('#feed-card')).toContainText('Feeding');
  await page.locator('#feed-card button.hero-feed').click();
  await expect(page.locator('#feed-dialog')).toBeVisible();
  await expect(breast.getByRole('heading', { name: 'Breastfeed' })).toBeVisible();
  await expect(breast.getByRole('button', { name: 'Pause' })).toBeVisible();
  await expect(breast.locator('#breast-notes')).toHaveValue('still feeding');
  await breast.getByRole('button', { name: 'Pause' }).click();
  await expect(breast.getByRole('button', { name: 'Start Left' })).toBeVisible();
  await breast.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Breastfeed');
  await expect(page.locator('#feed-dialog')).toBeHidden();
  await expect(page.locator('#feed-card')).not.toContainText('Feeding');

  await page.getByRole('button', { name: 'Add a pump' }).click();
  const pump = page.locator('#pump-sheet');
  await expect(pump.getByRole('heading', { name: 'Pump' })).toBeVisible();
  const pumping = pump.getByRole('button', { name: 'Pause' });
  if (await pumping.count()) {
    await pumping.first().click();
    await expect(pump.getByRole('button', { name: 'Pause' })).toHaveCount(0);
    await pump.getByRole('button', { name: 'Save' }).click();
    await expect(page.locator('#pump-dialog')).toBeHidden();
    await expect(page.locator('#pump-card')).not.toContainText('Pumping');
    await page.getByRole('button', { name: 'Add a pump' }).click();
    await expect(pump.getByRole('heading', { name: 'Pump' })).toBeVisible();
  }
  await pump.getByRole('button', { name: 'Start Left' }).click();
  await expect(pump.getByRole('button', { name: 'Pause' })).toBeVisible();
  await pump.locator('input[name="left_ml"]').fill('25');
  await pump.locator('#pump-notes').fill('still pumping');
  await pump.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Pump');
  await expect(page.locator('#pump-dialog')).toBeHidden();
  await expect(page.locator('#pump-card')).toContainText('Pumping');
  await page.locator('#pump-card button.hero-pump').click();
  await expect(pump.getByRole('button', { name: 'Pause' })).toBeVisible();
  await expect(pump.locator('input[name="left_ml"]')).toHaveValue('25');
  await expect(pump.locator('#pump-notes')).toHaveValue('still pumping');
  await pump.getByRole('button', { name: 'Pause' }).click();
  await expect(pump.getByRole('button', { name: 'Pause' })).toHaveCount(0);
  await pump.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#pump-dialog')).toBeHidden();
  await expect(page.locator('#pump-card')).not.toContainText('Pumping');
});

test('deleting a saved diaper asks first and undo puts it back', async ({ page }) => {
  await login(page, 'synth_parent');
  await page.locator('#diaper-card .diaper-launch').click();
  const sheet = page.locator('#diaper-sheet');
  await expect(sheet.getByText('Delete this entry?')).toHaveCount(0);
  await sheet.getByRole('button', { name: 'Wet' }).click();
  await sheet.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Wet diaper');
  await page.locator('#diaper-card a.act-line').first().click();
  await expect(sheet.getByRole('heading', { name: 'Diaper' })).toBeVisible();
  const historyHref = await sheet.locator('a[href*="/history/"]').getAttribute('href');
  expect(historyHref).not.toBeNull();
  const eventId = historyHref!.split('/events/')[1].split('/')[0];
  const row = page.locator(`#diaper-card a[data-diaper-id="${eventId}"]`);
  await expect(row).toHaveCount(1);
  await sheet.getByRole('button', { name: 'Delete', exact: true }).click();
  await expect(sheet.getByText('Delete this entry?')).toBeVisible();
  await sheet.getByRole('button', { name: 'Delete entry' }).click();
  await expect(page.locator('#log-toast')).toContainText('Deleted.');
  await expect(page.locator('#log-toast')).toContainText('Undo');
  await expect(page.locator('#diaper-dialog')).toBeHidden();
  await expect(row).toHaveCount(0);
  await page.locator('#log-toast').getByRole('button', { name: 'Undo' }).click();
  await expect(page.locator('#log-toast')).toContainText('Restored');
  await expect(row).toHaveCount(1);
});
