import { test, expect, signIn, submit, settled, checkedSortLabel } from './fixtures';
import type { Page } from '@playwright/test';

function chartContained() {
  const canvas = document.querySelector<HTMLCanvasElement>('#cash-flow-chart')!;
  const box = canvas.getBoundingClientRect();
  const parent = canvas.parentElement!.getBoundingClientRect();
  return box.width > 0 && box.left >= parent.left && box.right <= parent.right && box.right <= innerWidth
    && Math.abs(canvas.width / devicePixelRatio - box.width) < 1;
}

// #368: assert the previously untested enlarged-text branch on desktop and iPhone SE.
test('Home values and expanded chart reflow with 200 percent root text size', async ({ page }, info) => {
  await signIn(page);
  const phone = info.project.name.startsWith('phone');
  // #386 regression check: chart state is attached on failure. The deterministic last-frame race below
  // reproduces the #386 cause, so one reflow replaces the earlier thirty.
  await page.setViewportSize({ width: phone ? 375 : 1280, height: phone ? 667 : 900 });
  const amounts = page.locator('[aria-label="Key numbers"] p > span');
  await expect(amounts).toHaveCount(3);
  const originalAmounts = await amounts.allTextContents();
  await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
  await expect(page.locator('html')).toHaveAttribute('data-theme', info.project.use.colorScheme as string);
  if (phone) await page.getByText('Income, spending, and net by period', { exact: true }).click();
  const chart = page.locator('#cash-flow-chart');
  await expect(chart).toBeVisible();
  try {
    await expect.poll(() => page.evaluate(chartContained)).toBe(true);
  } catch (error) {
    await info.attach('chart-resize-state', {
      contentType: 'application/json',
      body: JSON.stringify(await page.evaluate(() => {
        const canvas = document.querySelector<HTMLCanvasElement>('#cash-flow-chart')!;
        const chart = (window as any).Chart?.getChart(canvas);
        return {
          canvas: canvas.getBoundingClientRect().toJSON(),
          parent: canvas.parentElement!.getBoundingClientRect().toJSON(),
          bitmapWidth: canvas.width, bitmapHeight: canvas.height,
          dpr: devicePixelRatio, viewport: innerWidth, style: canvas.style.cssText,
          chartWidth: chart?.width, chartHeight: chart?.height,
          chartDpr: chart?.currentDevicePixelRatio, pending: chart?._resizeBeforeDraw,
          animating: chart && (window as any).Chart.animator.running(chart),
          fonts: document.fonts.status,
        };
      })),
    });
    throw error;
  }
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await expect(amounts).toHaveText(originalAmounts);
  expect(await amounts.evaluateAll(elements => elements.every(element => {
    const box = element.getBoundingClientRect();
    const parent = element.parentElement!.getBoundingClientRect();
    return box.left >= parent.left && box.right <= parent.right;
  }))).toBe(true);
  await page.locator('#cash-flow-filters > summary').click();
  await expect(page.getByRole('button', { name: 'Update', exact: true })).toBeVisible();
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await expect.poll(() => page.evaluate(() => getComputedStyle(document.documentElement).fontSize)).toBe('32px');
});

// #386: Chart.js defers a resize that arrives while finished animations are still queued
// and applies it on the next draw. Land the container's resize in the final animation frame.
test('Home chart applies a resize observed in its last animation frame', async ({ page }, info) => {
  await signIn(page);
  if (info.project.name.startsWith('phone')) await page.getByText('Income, spending, and net by period', { exact: true }).click();
  await expect(page.locator('#cash-flow-chart')).toBeVisible();
  await page.evaluate(() => new Promise<void>(resolve => {
    const Chart = (window as any).Chart;
    const realNow = Date.now;
    let narrowed = false;
    let done = false;
    Chart.defaults.animation.onProgress = ({ chart, currentStep, numSteps }: any) => {
      if (done || chart.canvas.id !== 'cash-flow-chart') return;
      if (narrowed) {
        if (currentStep < numSteps) return;
        done = true;
        Date.now = realNow;
        delete Chart.defaults.animation.onProgress;
        resolve();
        return;
      }
      // The ResizeObserver reports this in the next frame, which the clock jump makes the last.
      narrowed = true;
      const parent = chart.canvas.parentElement;
      parent.style.width = parent.getBoundingClientRect().width - 40 + 'px';
      Date.now = () => realNow() + 60_000;
    };
    window.dispatchEvent(new Event('financial-planner:themechange'));
  }));
  await expect.poll(() => page.evaluate(chartContained)).toBe(true);
});

// #390: use each project's browser at the same 320px viewport in both themes.
test('320px Home filters reflow with 200 percent text and a reachable close action', async ({ page }, info) => {
  await page.setViewportSize({ width: 320, height: 667 });
  await signIn(page);
  const amounts = page.locator('[aria-label="Key numbers"] p > span');
  const originalAmounts = await amounts.allTextContents();
  await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
  await expect(page.locator('html')).toHaveAttribute('data-theme', info.project.use.colorScheme as string);
  const panel = page.locator('#cash-flow-filters');
  const summary = panel.locator('summary');
  await summary.click();
  const close = panel.getByRole('button', { name: 'Close filters', exact: true });
  await close.scrollIntoViewIfNeeded();
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await expect.poll(() => close.evaluate(element => {
    const header = element.closest('[data-filters-header]')!.getBoundingClientRect();
    const box = element.getBoundingClientRect();
    const dock = document.querySelector('nav.dock')!.getBoundingClientRect();
    return {
      headerContained: header.left >= 0 && header.right <= innerWidth,
      actionContained: box.left >= 0 && box.right <= innerWidth && box.top >= 0 && box.bottom <= dock.top,
      touchTarget: box.width >= 44 && box.height >= 44,
      receivesHits: [box.top + 2, box.top + box.height / 2, box.bottom - 2]
        .every(y => element.contains(document.elementFromPoint(box.left + box.width / 2, y))),
    };
  })).toEqual({ headerContained: true, actionContained: true, touchTarget: true, receivesHits: true });
  await expect(amounts).toHaveText(originalAmounts);
  await close.click();
  await expect(panel).not.toHaveAttribute('open', '');
  await expect(summary).toBeFocused();
  await summary.press('Enter');
  await expect(close).toBeVisible();
  await close.focus();
  await close.press('Enter');
  await expect(panel).not.toHaveAttribute('open', '');
  await expect(summary).toBeFocused();
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(await page.evaluate(() => getComputedStyle(document.documentElement).fontSize)).toBe('32px');
});

// Leaf-most elements that run past the viewport outside any horizontal scroller: names the
// widest offender in a failure message instead of only "expected true".
function pageOverflowers() {
  const scrolls = (element: Element) => ['auto', 'scroll', 'hidden', 'clip'].includes(getComputedStyle(element).overflowX);
  const past = (element: Element) => element.getBoundingClientRect().right > innerWidth + 0.5;
  const contained = (element: Element) => {
    for (let parent = element.parentElement; parent && parent !== document.body; parent = parent.parentElement) if (scrolls(parent)) return true;
    return false;
  };
  return [...document.body.querySelectorAll('*')]
    .filter(element => past(element) && !contained(element) && (scrolls(element) || ![...element.children].some(past)))
    .slice(0, 5)
    .map(element => element.tagName.toLowerCase() + '.' + [...element.classList].join('.') + ' "' + (element.textContent || '').trim().slice(0, 40) + '" ' + Math.round(element.getBoundingClientRect().width) + 'px');
}

async function reflowState(page: Page) {
  const excess = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
  return excess <= 0 ? 'fits' : excess + ' px over: ' + (await page.evaluate(pageOverflowers)).join('; ');
}

// #902 and #903: the strict phone-width loop with 200% root text, in each project's browser and
// theme. A goal and a recorded balance give the Goals and Net worth pages their full layouts.
test('Accounts, Recurring, Add transaction, Net worth, Funding plan, Goals and Budgets reflow at 320 and 375 px with 200 percent text', async ({ page }, info) => {
  test.setTimeout(300_000);
  await signIn(page);
  await page.goto('/planning/goals/');
  const goalForm = page.locator('form').filter({ has: page.getByRole('button', { name: 'Add goal', exact: true }) });
  await goalForm.getByLabel('Name', { exact: true }).fill('Synthetic emergency fund');
  await goalForm.getByLabel('Target amount').fill('1200.00');
  await submit(page, goalForm.getByRole('button', { name: 'Add goal', exact: true }));
  await expect(page.locator('main li.card').filter({ hasText: 'Synthetic emergency fund' })).toBeVisible();
  await page.goto('/accounts/');
  const balances = await page.locator('main tr').filter({ hasText: 'Synthetic Investment' }).locator('a[href$="/balances/"]').first().getAttribute('href');
  await page.goto(balances!);
  await page.getByLabel('Date', { exact: true }).fill(new Intl.DateTimeFormat('en-CA', { timeZone: 'America/New_York' }).format(new Date()));
  await page.getByLabel('Amount', { exact: true }).fill('10000.00');
  await submit(page, page.getByRole('button', { name: 'Record balance', exact: true }));
  const paths = ['/accounts/', '/recurring/', '/transactions/add/', '/net-worth/', '/planning/goals/plan/', '/planning/goals/', '/planning/budgets/'];
  for (const width of [375, 320]) {
    await page.setViewportSize({ width, height: 667 });
    for (const path of paths) {
      await page.goto(path);
      await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
      await expect(page.locator('html')).toHaveAttribute('data-theme', info.project.use.colorScheme as string);
      expect.soft(await settled(() => reflowState(page), path + ' at ' + width), path + ' at ' + width).toBe('fits');
      if (path === '/accounts/') {
        // An open row menu stays on the page too.
        const menu = page.getByLabel('More actions for Synthetic Investment', { exact: true }).filter({ visible: true });
        await menu.click();
        await expect.soft(menu.locator('..').getByRole('link', { name: 'Record balance', exact: true })).toBeInViewport({ ratio: 1 });
        expect.soft(await settled(() => reflowState(page), path + ' menu at ' + width), path + ' menu at ' + width).toBe('fits');
      }
      if (path === '/accounts/' || path === '/net-worth/') {
        // The checked sort order stays fully visible once layout settles (#902).
        const form = page.locator('form[data-account-sort="' + (path === '/accounts/' ? 'accounts' : 'net_worth') + '"]');
        expect.soft(await settled(() => form.evaluate(checkedSortLabel), path + ' sort at ' + width), path + ' sort at ' + width)
          .toMatchObject({ label: 'Default order', textFits: true, inCard: true, inViewport: true });
      }
      expect(await page.evaluate(() => getComputedStyle(document.documentElement).fontSize)).toBe('32px');
    }
  }
});

// Review on a8dbb89: at default text size, key money figures keep their designed size whenever
// the figure fits its tile with 10% to spare, and never overflow it (#903 reflow must not cost 100% text).
test('Key money figures keep their size at 100 percent text when they fit', async ({ page }, info) => {
  await signIn(page);
  await page.goto('/accounts/');
  const balances = await page.locator('main tr').filter({ hasText: 'Synthetic Investment' }).locator('a[href$="/balances/"]').first().getAttribute('href');
  await page.goto(balances!);
  await page.getByLabel('Date', { exact: true }).fill(new Intl.DateTimeFormat('en-CA', { timeZone: 'America/New_York' }).format(new Date()));
  await page.getByLabel('Amount', { exact: true }).fill('10000.00');
  await submit(page, page.getByRole('button', { name: 'Record balance', exact: true }));
  const sizes = info.project.name.startsWith('phone') ? [375, 320] : [1280, 1440];
  for (const width of sizes) {
    await page.setViewportSize({ width, height: 900 });
    for (const path of ['/recurring/', '/net-worth/']) {
      await page.goto(path);
      const figures = await settled(() => page.locator('.key-amount > span').evaluateAll(spans => spans.map(span => {
        const designed = parseFloat(getComputedStyle(span.parentElement!).fontSize);
        const actual = parseFloat(getComputedStyle(span).fontSize);
        const style = getComputedStyle(span);
        const context = document.createElement('canvas').getContext('2d')!;
        context.font = style.fontWeight + ' ' + designed + 'px ' + style.fontFamily;
        const tile = span.parentElement!.parentElement!;
        const room = tile.clientWidth - parseFloat(getComputedStyle(tile).paddingLeft) - parseFloat(getComputedStyle(tile).paddingRight);
        const natural = context.measureText(span.textContent!.trim()).width;
        return { text: span.textContent!.trim(), designed, actual, room: Math.floor(room), natural: Math.ceil(natural), overflow: span.getBoundingClientRect().right > tile.getBoundingClientRect().right + 0.5 };
      })), path + ' at ' + width);
      expect(figures.length, path).toBeGreaterThan(0);
      for (const figure of figures) {
        const label = path + ' at ' + width + ': ' + JSON.stringify(figure);
        expect.soft(figure.overflow, label).toBe(false);
        // CSS sizes by character count, not measured text, so a figure within 10% of its tile may shrink.
        if (figure.natural * 1.1 <= figure.room) expect.soft(figure.actual, label).toBe(figure.designed);
      }
    }
  }
});
