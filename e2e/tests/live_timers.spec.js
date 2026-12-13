const { expect, test } = require('@playwright/test');
const { login } = require('./helpers');

test.use({ viewport: { width: 390, height: 844 } });

function parseDuration(text) {
  const hours = text.match(/(\d+)\s*h/i);
  const minutes = text.match(/(\d+)\s*m/i);
  const seconds = text.match(/(\d+)\s*s/i);
  return (hours ? Number(hours[1]) : 0) * 3600
    + (minutes ? Number(minutes[1]) : 0) * 60
    + (seconds ? Number(seconds[1]) : 0);
}

async function advanced(page, locator, ms) {
  const before = parseDuration(await locator.innerText());
  await page.evaluate((delta) => {
    window.__advanceTime(delta);
    document.dispatchEvent(new Event('visibilitychange'));
    window.dispatchEvent(new Event('pageshow'));
  }, ms);
  const jumped = before + Math.floor(ms / 1000);
  await expect.poll(async () => parseDuration(await locator.innerText()), {
    timeout: 4000,
  }).toBeGreaterThanOrEqual(jumped - 2);
  const after = parseDuration(await locator.innerText());
  expect(after - before).toBeLessThan(Math.floor(ms / 1000) + 3);
}

test('sleep, breast, and pump timers follow the wall clock', async ({ page }) => {
  await page.addInitScript(() => {
    const real = Date.now.bind(Date);
    let extra = 0;
    Date.now = () => real() + extra;
    window.__advanceTime = (ms) => {
      extra += ms;
    };
  });
  await login(page, 'synth_parent');

  await page.getByRole('button', { name: 'Add sleep' }).click();
  const sleep = page.locator('#sleep-sheet');
  await expect(sleep.getByRole('heading', { name: 'Sleep' })).toBeVisible();
  const stop = sleep.getByRole('button', { name: 'Stop Timer' });
  if (await stop.count()) {
    await stop.click();
    await expect(sleep.locator('[data-end-label]')).not.toHaveText('Add');
    await sleep.getByRole('button', { name: 'Save' }).click();
    await expect(page.locator('#sleep-dialog')).toBeHidden();
    await page.getByRole('button', { name: 'Add sleep' }).click();
  }
  await sleep.getByRole('button', { name: 'Start Timer' }).click();
  await expect(sleep.getByRole('button', { name: 'Stop Timer' })).toBeVisible();
  await advanced(page, sleep.locator('#sleep-clock'), 8000);
  await page.locator('#sleep-dialog').getByRole('button', { name: 'Close' }).click();
  const sleepCard = page.locator('#sleep-card [data-live-timer]').first();
  await expect(sleepCard).toBeVisible();
  await expect(page.locator('#sleep-card')).toContainText('Sleeping since');
  await advanced(page, sleepCard, 8 * 60 * 1000);
  await page.locator('#sleep-card button.hero-sleep').click();
  await sleep.getByRole('button', { name: 'Stop Timer' }).click();
  await expect(sleep.locator('[data-end-label]')).not.toHaveText('Add');
  await sleep.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#sleep-dialog')).toBeHidden();

  await page.locator('#feed-card .feed-launch').click();
  await page.getByRole('button', { name: 'Breastfeed' }).click();
  const breast = page.locator('#feed-breast');
  await expect(breast.getByRole('heading', { name: 'Breastfeed' })).toBeVisible();
  const left = breast.locator('[data-side="left"] .side-pill');
  if ((await left.innerText()).includes('Pause')) {
    await left.click();
    await expect(breast.getByRole('button', { name: 'Start Left' })).toBeVisible();
    await breast.getByRole('button', { name: 'Save' }).click();
    await expect(page.locator('#feed-dialog')).toBeHidden();
    await page.locator('#feed-card .feed-launch').click();
    await page.getByRole('button', { name: 'Breastfeed' }).click();
  }
  await breast.getByRole('button', { name: 'Start Left' }).click();
  await expect(breast.getByRole('button', { name: 'Pause' })).toBeVisible();
  const breastSeconds = breast.locator('[data-seconds="left"]');
  const breastBefore = Number(await breastSeconds.innerText());
  await page.evaluate(() => {
    window.__advanceTime(5000);
    document.dispatchEvent(new Event('visibilitychange'));
    window.dispatchEvent(new Event('pageshow'));
  });
  await expect.poll(async () => {
    const after = Number(await breastSeconds.innerText());
    return (after - breastBefore + 60) % 60;
  }, { timeout: 4000 }).toBeGreaterThanOrEqual(3);
  await page.locator('#feed-dialog').getByRole('button', { name: 'Close' }).click();
  const feedCard = page.locator('#feed-card [data-live-timer]').first();
  await expect(feedCard).toBeVisible();
  await expect(page.locator('#feed-card')).toContainText('Feeding');
  await advanced(page, feedCard, 8000);
  await page.locator('#feed-card button.hero-feed').click();
  await breast.getByRole('button', { name: 'Pause' }).click();
  await expect(breast.getByRole('button', { name: 'Start Left' })).toBeVisible();
  await breast.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#feed-dialog')).toBeHidden();

  await page.getByRole('button', { name: 'Add a pump' }).click();
  const pump = page.locator('#pump-sheet');
  await expect(pump.getByRole('heading', { name: 'Pump' })).toBeVisible();
  if (await pump.getByRole('button', { name: 'Pause' }).count()) {
    await pump.getByRole('button', { name: 'Pause' }).first().click();
    await expect(pump.getByRole('button', { name: 'Pause' })).toHaveCount(0);
    await pump.getByRole('button', { name: 'Save' }).click();
    await expect(page.locator('#pump-dialog')).toBeHidden();
    await page.getByRole('button', { name: 'Add a pump' }).click();
  }
  await pump.getByRole('button', { name: 'Start Left' }).click();
  await expect(pump.getByRole('button', { name: 'Pause' })).toBeVisible();
  const pumpClock = pump.locator('#pump-total-time');
  const pumpBefore = parseDuration(await pumpClock.innerText());
  await page.evaluate(() => {
    window.__advanceTime(70000);
    document.dispatchEvent(new Event('visibilitychange'));
    window.dispatchEvent(new Event('pageshow'));
  });
  await expect.poll(async () => parseDuration(await pumpClock.innerText()), {
    timeout: 4000,
  }).toBeGreaterThanOrEqual(pumpBefore + 60);
  await page.locator('#pump-dialog').getByRole('button', { name: 'Close' }).click();
  const pumpCard = page.locator('#pump-card [data-live-timer]').first();
  await expect(pumpCard).toBeVisible();
  await expect(page.locator('#pump-card')).toContainText('Pumping');
  await advanced(page, pumpCard, 8000);
  await page.locator('#pump-card button.hero-pump').click();
  await pump.getByRole('button', { name: 'Pause' }).click();
  await expect(pump.getByRole('button', { name: 'Pause' })).toHaveCount(0);
  await pump.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#pump-dialog')).toBeHidden();
  await expect(page.locator('#pump-card')).not.toContainText('Pumping');
});
