import { expect, type Locator, type Page } from '@playwright/test';

export const PASSWORD = 'synthetic-not-a-real-password';

export async function login(page: Page, username: string): Promise<void> {
  await page.goto('/login/');
  await page.getByLabel('Username').fill(username);
  await page.getByLabel('Password').fill(PASSWORD);
  await page.getByRole('button', { name: 'Log in' }).click();
  await expect(page.locator('#activity')).toBeVisible();
}

export type Rgb = [number, number, number];

export function contrastRatio(foreground: Rgb, background: Rgb): number {
  const channel = (value: number): number => {
    const scaled = value / 255;
    return scaled <= 0.03928 ? scaled / 12.92 : ((scaled + 0.055) / 1.055) ** 2.4;
  };
  const lum = (rgb: Rgb): number =>
    0.2126 * channel(rgb[0]) + 0.7152 * channel(rgb[1]) + 0.0722 * channel(rgb[2]);
  const lighter = Math.max(lum(foreground), lum(background));
  const darker = Math.min(lum(foreground), lum(background));
  return (lighter + 0.05) / (darker + 0.05);
}

export async function colors(
  locator: Locator,
): Promise<{ foreground: Rgb; background: Rgb }> {
  const pair = await locator.evaluate((el) => {
    const parse = (value: string): { rgb: [number, number, number]; alpha: number } | null => {
      const match = value.match(/rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?\)/);
      if (!match) return null;
      return {
        rgb: [Number(match[1]), Number(match[2]), Number(match[3])],
        alpha: match[4] === undefined ? 1 : Number(match[4]),
      };
    };
    let node: Element | null = el;
    let background: [number, number, number] | null = null;
    while (node) {
      const parsed = parse(getComputedStyle(node).backgroundColor);
      if (parsed && parsed.alpha > 0.9) {
        background = parsed.rgb;
        break;
      }
      node = node.parentElement;
    }
    const fg = parse(getComputedStyle(el).color);
    return {
      foreground: fg ? fg.rgb : null,
      background,
    };
  });
  expect(pair.foreground).not.toBeNull();
  expect(pair.background).not.toBeNull();
  return {
    foreground: pair.foreground!,
    background: pair.background!,
  };
}

export async function overflows(page: Page): Promise<string[]> {
  return page.evaluate(() => {
    const width = document.documentElement.clientWidth;
    const bad: string[] = [];
    for (const el of document.querySelectorAll('*')) {
      const rect = el.getBoundingClientRect();
      if (rect.width === 0 || rect.height === 0) continue;
      if (rect.right > width + 2) {
        bad.push(`${el.tagName}.${el.className || ''}:${Math.round(rect.right)}>${width}`);
      }
    }
    return bad;
  });
}
