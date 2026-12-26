import { expect, test, type Page } from '@playwright/test';
import { login } from './helpers';

test.use({ viewport: { width: 390, height: 844 } });

async function entries(page: Page): Promise<number> {
  return page.locator('#activity a.act-line').count();
}

async function closeWithX(page: Page, dialog: string): Promise<void> {
  const sheet = page.locator(dialog);
  const close = sheet.getByRole('button', { name: 'Close' });
  await expect(close).toBeVisible();
  const box = await close.boundingBox();
  expect(box).not.toBeNull();
  expect(Math.round(box!.width)).toBeGreaterThanOrEqual(44);
  expect(Math.round(box!.height)).toBeGreaterThanOrEqual(44);
  await close.click();
  await expect(sheet).toBeHidden();
}

test('closing a sheet does not create an entry or stop a timer', async ({ page }) => {
  await login(page, 'synth_parent');
  const before = await entries(page);

  await page.getByRole('button', { name: 'Add sleep' }).click();
  await expect(page.locator('#sleep-sheet')).toBeVisible();
  await closeWithX(page, '#sleep-dialog');
  expect(await entries(page)).toBe(before);

  await page.getByRole('button', { name: 'Add sleep' }).click();
  await expect(page.locator('#sleep-sheet')).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(page.locator('#sleep-dialog')).toBeHidden();
  expect(await entries(page)).toBe(before);

  await page.locator('#feed-card .feed-launch').click();
  await expect(page.getByRole('button', { name: 'Breastfeed' })).toBeVisible();
  await page.mouse.click(12, 12);
  await expect(page.locator('#feed-dialog')).toBeHidden();
  expect(await entries(page)).toBe(before);

  const kinds: [string, string][] = [
    ['Breastfeed', '#feed-breast'],
    ['Bottle Feed', '#feed-bottle'],
    ['Solids', '#feed-solids'],
    ['Combo Feed', '#feed-combo'],
  ];
  for (const [name, id] of kinds) {
    await page.locator('#feed-card .feed-launch').click();
    await page.getByRole('button', { name }).click();
    await expect(page.locator(id)).toBeVisible();
    await closeWithX(page, '#feed-dialog');
    expect(await entries(page)).toBe(before);
  }

  await page.getByRole('button', { name: 'Add a pump' }).click();
  await expect(page.locator('#pump-sheet')).toBeVisible();
  await closeWithX(page, '#pump-dialog');
  expect(await entries(page)).toBe(before);

  await page.getByRole('button', { name: 'Add a diaper' }).click();
  await expect(page.locator('#diaper-sheet')).toBeVisible();
  await closeWithX(page, '#diaper-dialog');
  expect(await entries(page)).toBe(before);

  await page.locator('#open-summary').click();
  await expect(
    page.locator('#summary-sheet').getByRole('heading', { name: 'Summary' }),
  ).toBeVisible();
  await closeWithX(page, '#summary-sheet');
  expect(await entries(page)).toBe(before);

  await page.getByRole('button', { name: 'Add sleep' }).click();
  const sleep = page.locator('#sleep-sheet');
  await expect(sleep.getByRole('button', { name: /Timer/ })).toBeVisible();
  const startedSleep = !(await sleep.getByRole('button', { name: 'Stop Timer' }).isVisible());
  if (startedSleep) {
    await sleep.getByRole('button', { name: 'Start Timer' }).click();
    await expect(sleep.getByRole('button', { name: 'Stop Timer' })).toBeVisible();
    await expect(page.locator('#sleep-card')).toContainText('Sleeping');
    const running = await entries(page);
    await closeWithX(page, '#sleep-dialog');
    expect(await entries(page)).toBe(running);
  } else {
    await closeWithX(page, '#sleep-dialog');
  }
  await expect(page.locator('#sleep-card')).toContainText('Sleeping');
  await page.getByRole('button', { name: 'Add sleep' }).click();
  await expect(
    page.locator('#sleep-sheet').getByRole('button', { name: 'Stop Timer' }),
  ).toBeVisible();
  await closeWithX(page, '#sleep-dialog');
  await expect(page.locator('#sleep-card')).toContainText('Sleeping');
  await page.getByRole('button', { name: 'Add sleep' }).click();
  const stopping = page.locator('#sleep-sheet');
  await stopping.getByRole('button', { name: 'Stop Timer' }).click();
  await expect(stopping.locator('[data-end-label]')).not.toHaveText('Add');
  await stopping.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Sleep');
  await expect(page.locator('#sleep-card')).not.toContainText('Sleeping');

  await page.locator('#feed-card .feed-launch').click();
  await page.getByRole('button', { name: 'Breastfeed' }).click();
  const breast = page.locator('#feed-breast');
  const leftPill = breast.locator('[data-side="left"] .side-pill');
  await expect(leftPill).toBeVisible();
  const startedFeed = !(await leftPill.innerText()).includes('Pause');
  if (startedFeed) {
    await breast.getByRole('button', { name: 'Start Left' }).click();
    await expect(breast.getByRole('button', { name: 'Pause' })).toBeVisible();
    await expect(page.locator('#feed-card')).toContainText('Feeding');
    const feeding = await entries(page);
    await closeWithX(page, '#feed-dialog');
    expect(await entries(page)).toBe(feeding);
  } else {
    await closeWithX(page, '#feed-dialog');
  }
  await page.locator('#feed-card button.hero-feed').click();
  await expect(page.locator('#feed-breast').getByRole('button', { name: 'Pause' })).toBeVisible();
  await closeWithX(page, '#feed-dialog');
  await expect(page.locator('#feed-card')).toContainText('Feeding');
  await page.locator('#feed-card button.hero-feed').click();
  await page.locator('#feed-breast').getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#feed-breast').getByRole('button', { name: 'Pause' })).toBeVisible();
  await expect(page.locator('#feed-card')).toContainText('Feeding');
  await page.locator('#feed-breast').getByRole('button', { name: 'Pause' }).click();
  await expect(
    page.locator('#feed-breast').getByRole('button', { name: 'Start Left' }),
  ).toBeVisible();
  await page.locator('#feed-breast').getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#log-toast')).toContainText('Saved Breastfeed');
  await expect(page.locator('#feed-card')).not.toContainText('Feeding');
});
