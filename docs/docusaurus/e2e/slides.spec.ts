// Copyright (c) Microsoft Corporation.
// SPDX-License-Identifier: MIT
// Adapted from microsoft/hve-core docs/docusaurus/e2e/slides.spec.ts as of commit d059ef41abdd1364a717014a544e9b65ef6bb944

import AxeBuilder from '@axe-core/playwright';
import { expect, test, type Page } from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';

import {
  expectNoUnexpectedPageErrors,
  expectPageReady,
  siteRoute,
  watchUnexpectedPageErrors,
} from './accessibility-helpers';
import { evidence } from './evidence-cell-reporter';

const deckSlug = 'architecture-and-tiered-adoption';
const deckRoute = `/slides/${deckSlug}.html`;
const tags = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'];

test.beforeEach(({ page }) => watchUnexpectedPageErrors(page));
test.afterEach(({ page }) => expectNoUnexpectedPageErrors(page));

async function openDeck(page: Page): Promise<void> {
  await page.goto(siteRoute(deckRoute));
  await expect(page.locator('html')).toHaveAttribute('data-deck-ready', 'true');
}

async function expectReadingReflow(page: Page): Promise<void> {
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1),
  ).toBe(true);
  const clipped = await page.locator('section.present').evaluate((section) =>
    [...section.querySelectorAll<HTMLElement>('*')]
      .filter((element) => {
        const box = element.getBoundingClientRect();
        return box.width > 0 && (box.left < -1 || box.right > window.innerWidth + 1);
      })
      .map((element) => element.className || element.tagName),
  );
  expect(clipped).toEqual([]);
}

test('presentation gallery is keyboard reachable in light and dark', evidence(
  'dcs03-dcs09-presentations-gallery',
  [
    { journeyId: 'DCS03', method: 'PLAYWRIGHT_KEYBOARD' },
    { journeyId: 'DCS09', method: 'PLAYWRIGHT_VISUAL' },
    { journeyId: 'DCS14', method: 'PLAYWRIGHT_KEYBOARD' },
    { journeyId: 'DCS14', method: 'PLAYWRIGHT_VISUAL' },
  ],
), async ({ page }) => {
  await page.goto(siteRoute('/slides/'));
  await expectPageReady(page);
  const skip = page.getByRole('link', { name: 'Skip to main content', exact: true });
  await page.keyboard.press('Tab');
  await expect(skip).toBeFocused();
  await skip.press('Enter');
  await page.keyboard.press('Tab');

  const title = 'Physical AI Toolchain: Architecture and Tiered Adoption';
  await expect(page.getByRole('link', { name: `Open ${title}`, exact: true })).toBeFocused();
  await expect(page.getByRole('link', { name: `Download ${title} (HTML)`, exact: true }))
    .toHaveAttribute('download');

  for (const theme of ['light', 'dark'] as const) {
    await page.emulateMedia({ colorScheme: theme });
    await expect(page.locator('html')).toHaveAttribute('data-theme', theme);
    await page.setViewportSize({ width: 320, height: 800 });
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1),
    ).toBe(true);
    expect((await new AxeBuilder({ page }).withTags(tags).analyze()).violations).toEqual([]);
  }
});

test('deck preserves document semantics, slide state and focus', evidence(
  'dcs02-dcs03-presentation-semantics',
  [
    { journeyId: 'DCS02', method: 'PLAYWRIGHT_TREE' },
    { journeyId: 'DCS03', method: 'PLAYWRIGHT_KEYBOARD' },
    { journeyId: 'DCS14', method: 'PLAYWRIGHT_KEYBOARD' },
    { journeyId: 'DCS14', method: 'PLAYWRIGHT_LIVE_REGION' },
    { journeyId: 'DCS14', method: 'PLAYWRIGHT_TREE' },
  ],
), async ({ page }) => {
  await page.setViewportSize({ width: 1600, height: 900 });
  await openDeck(page);
  await expect(page.locator('[role="application"]')).toHaveCount(0);
  await expect(page.getByRole('main', { name: 'Presentation' }))
    .toHaveAttribute('aria-roledescription', 'presentation');
  await expect(page.locator('section.present')).toHaveAttribute('role', 'group');
  await expect(page.locator('section.present')).toHaveAttribute('aria-roledescription', 'slide');
  await expect(page.locator('section.present')).toHaveAttribute(
    'aria-label',
    'Architecture and Tiered Adoption, 1 of 9',
  );

  for (const name of ['Sources', 'Notes', 'Keys']) {
    const opener = page.getByRole('button', { name, exact: true });
    await opener.focus();
    await opener.press('Enter');
    const dialog = page.getByRole('dialog');
    await expect(dialog).toBeVisible();
    await expect(dialog.getByRole('button', { name: 'Close Esc', exact: true })).toBeFocused();
    await page.keyboard.press('Shift+Tab');
    expect(await dialog.evaluate((element) => element.contains(document.activeElement))).toBe(true);
    await page.keyboard.press('Escape');
    await expect(opener).toBeFocused();
  }

  const main = page.getByRole('main', { name: 'Presentation' });
  await main.focus();
  await page.keyboard.press('s');
  await expect(page.getByRole('dialog')).toHaveCount(1);
  await page.keyboard.press('Escape');
  await page.getByRole('button', { name: 'Sources', exact: true }).focus();
  await page.keyboard.press('s');
  await expect(page.getByRole('dialog')).toHaveCount(0);

  await page.getByRole('button', { name: 'Next slide', exact: true }).press('Enter');
  await expect(page.locator('#opening')).toHaveAttribute('inert', '');
  await expect(page.locator('#opening')).toHaveAttribute('aria-hidden', 'true');
  await expect(page.locator('section.present')).toHaveAttribute(
    'aria-label',
    'One closed loop, one practical goal, 2 of 9',
  );
  await expect(page.locator('#announcement')).toHaveText(
    'Slide 2 of 9. One closed loop, one practical goal',
  );
});

test('every slide reflows with text spacing in reading view', evidence(
  'dcs09-presentation-reflow',
  [
    { journeyId: 'DCS09', method: 'PLAYWRIGHT_VISUAL' },
    { journeyId: 'DCS14', method: 'PLAYWRIGHT_VISUAL' },
  ],
), async ({ page }) => {
  test.setTimeout(180_000);
  await page.setViewportSize({ width: 320, height: 800 });
  await openDeck(page);
  await expect(page.getByRole('button', { name: 'Reading view' })).toHaveAttribute('aria-pressed', 'true');
  await page.addStyleTag({
    content: `
      * {
        line-height: 1.5 !important;
        letter-spacing: .12em !important;
        word-spacing: .16em !important;
      }
      p { margin-bottom: 2em !important; }
    `,
  });

  const ids = await page.locator('.slides > section').evaluateAll((sections) =>
    sections.map((section) => section.id),
  );
  expect(ids).toHaveLength(9);
  for (const id of ids) {
    await page.evaluate((value) => { location.hash = `#/${value}`; }, id);
    await expect(page.locator('section.present')).toHaveAttribute('id', id);
    await expectReadingReflow(page);
    expect((await new AxeBuilder({ page }).include('section.present').analyze()).violations).toEqual([]);
  }
});

test('deck remains usable at 200 percent browser zoom', evidence(
  'dcs09-presentation-zoom',
  [
    { journeyId: 'DCS09', method: 'PLAYWRIGHT_VISUAL' },
    { journeyId: 'DCS14', method: 'PLAYWRIGHT_VISUAL' },
  ],
), async ({ browser }) => {
  test.setTimeout(180_000);
  const context = await browser.newContext({
    viewport: { width: 640, height: 384 },
    deviceScaleFactor: 2,
  });
  const page = await context.newPage();
  try {
    await openDeck(page);
    for (const id of ['opening', 'architecture-flow', 'tier-ladder', 'choose-tier', 'next-steps']) {
      await page.evaluate((value) => { location.hash = `#/${value}`; }, id);
      await expect(page.locator('section.present')).toHaveAttribute('id', id);
      await expectReadingReflow(page);
      const control = page.locator('#presenter-controls button:not([disabled])').first();
      await control.focus();
      await expect(control).toBeFocused();
      const box = await control.boundingBox();
      expect(box?.width).toBeGreaterThanOrEqual(24);
      expect(box?.height).toBeGreaterThanOrEqual(24);
    }
  } finally {
    await context.close();
  }
});

test('deck preserves reduced motion, forced colors, reading and fullscreen controls', evidence(
  'dcs09-dcs11-presentation-preferences',
  [
    { journeyId: 'DCS09', method: 'PLAYWRIGHT_VISUAL' },
    { journeyId: 'DCS11', method: 'PLAYWRIGHT_VISUAL' },
    { journeyId: 'DCS14', method: 'PLAYWRIGHT_KEYBOARD' },
    { journeyId: 'DCS14', method: 'PLAYWRIGHT_VISUAL' },
  ],
), async ({ page }) => {
  await page.setViewportSize({ width: 1600, height: 900 });
  await page.emulateMedia({ reducedMotion: 'reduce', forcedColors: 'active' });
  await openDeck(page);
  const motion = page.getByRole('button', { name: /Motion/ });
  await expect(motion).toBeDisabled();
  await expect(motion).toHaveAttribute('aria-pressed', 'false');

  const reading = page.getByRole('button', { name: 'Reading view' });
  const initial = await reading.getAttribute('aria-pressed');
  await reading.press('Enter');
  await expect(reading).toHaveAttribute('aria-pressed', initial === 'true' ? 'false' : 'true');
  await reading.press('Enter');
  await expect(reading).toHaveAttribute('aria-pressed', initial!);

  const fullscreen = page.getByRole('button', { name: 'Full screen' });
  await fullscreen.press('Enter');
  await expect(fullscreen).toHaveAttribute('aria-pressed', 'true');
  await page.getByRole('button', { name: 'Exit full screen' }).press('Enter');
  await expect(fullscreen).toHaveAttribute('aria-pressed', 'false');
  await expect(fullscreen).toBeFocused();
  expect((await new AxeBuilder({ page }).withTags(tags).analyze()).violations).toEqual([]);
});

test('committed, staged and served deck bundles have byte parity', async ({ request }) => {
  const repositoryRoot = path.resolve(__dirname, '../../..');
  const committed = fs.readFileSync(
    path.join(repositoryRoot, `docs/slides/${deckSlug}.html`),
    'utf8',
  );
  const staged = fs.readFileSync(
    path.join(repositoryRoot, `docs/docusaurus/static/slides/${deckSlug}.html`),
    'utf8',
  );
  const response = await request.get(siteRoute(deckRoute));
  expect(response.ok()).toBe(true);
  expect(staged).toBe(committed);
  expect(await response.text()).toBe(committed);
});

test('reading view permits vertical touch scrolling', evidence(
  'dcs09-presentation-touch-scrolling',
  [
    { journeyId: 'DCS09', method: 'PLAYWRIGHT_VISUAL' },
    { journeyId: 'DCS14', method: 'PLAYWRIGHT_POINTER' },
  ],
), async ({ browser }) => {
  const page = await browser.newPage({
    viewport: { width: 390, height: 844 },
    isMobile: true,
    hasTouch: true,
  });
  try {
    await page.goto(`${siteRoute(deckRoute)}#/tier-ladder`);
    await expect(page.locator('html')).toHaveAttribute('data-deck-ready', 'true');
    await expect(page.getByRole('button', { name: 'Reading view' })).toHaveAttribute('aria-pressed', 'true');
    await expect(page.locator('.reveal')).toHaveCSS('touch-action', 'auto');
    const session = await page.context().newCDPSession(page);
    await session.send('Input.dispatchTouchEvent', {
      type: 'touchStart',
      touchPoints: [{ x: 180, y: 760 }],
    });
    for (const y of [650, 550, 450, 350]) {
      await session.send('Input.dispatchTouchEvent', {
        type: 'touchMove',
        touchPoints: [{ x: 180, y }],
      });
    }
    await session.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    await expect.poll(() => page.evaluate(() => scrollY)).toBeGreaterThan(0);
    await expect(page.locator('section.present')).toHaveAttribute('id', 'tier-ladder');
  } finally {
    await page.close();
  }
});
