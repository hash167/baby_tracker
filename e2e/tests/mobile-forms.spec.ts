import { expect, test } from '@playwright/test';

test.use({ viewport: { width: 390, height: 844 } });

test('login fields stay at least 16px and the page does not overflow', async ({
  page,
}) => {
  await page.goto('/login/');

  const viewport = page.locator('meta[name="viewport"]');
  await expect(viewport).toHaveAttribute(
    'content',
    'width=device-width, initial-scale=1, viewport-fit=cover',
  );

  for (const name of ['username', 'password']) {
    const field = page.locator(`input[name="${name}"]`);
    await expect(field).toBeVisible();
    const fontSize = await field.evaluate((node) =>
      Number.parseFloat(getComputedStyle(node).fontSize),
    );
    expect(fontSize).toBeGreaterThanOrEqual(16);
    const box = await field.boundingBox();
    expect(box).not.toBeNull();
    expect(box!.width).toBeLessThanOrEqual(390);
  }

  const overflow = await page.evaluate(() => {
    const root = document.documentElement;
    return root.scrollWidth - root.clientWidth;
  });
  expect(overflow).toBeLessThanOrEqual(1);
});
