import { test, expect, signIn, submit, settled, checkedSortLabel } from './fixtures';

// #369 and #370: these 200% cases now join the passing assertions, without retries/skips.
test('Budget rows and settings actions remain accessible with 200 percent text', async ({ page }, info) => {
  await signIn(page);
  await page.setViewportSize({ width: 1280, height: 900 });
  // Own an overall budget so the sidebar exists even at the start of a month,
  // when the seed's recent category spending can belong to the previous month.
  await page.goto('/planning/budgets/');
  await page.getByRole('button', { name: 'Add budget', exact: true }).filter({ visible: true }).click();
  const setupDialog = page.locator('#add-budget-dialog');
  await setupDialog.getByLabel('Category', { exact: true }).selectOption('');
  await setupDialog.getByLabel('Monthly amount').fill('1000.00');
  await submit(page, setupDialog.getByRole('button', { name: 'Add budget', exact: true }));
  for (const path of ['/planning/budgets/', '/settings/categories/', '/settings/audit/']) {
    await page.goto(path);
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    await expect(page.locator('html')).toHaveAttribute('data-theme', info.project.use.colorScheme as string);
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), { message: path }).toBe(true);
    if (path.includes('budgets')) {
      const rows = page.getByRole('region', { name: 'Budget amounts and actions' });
      // The test-owned overall budget keeps this present without attention cards.
      const summary = page.getByRole('complementary', { name: 'Month summary' });
      await expect(summary).toBeVisible();
      const bounds = await rows.boundingBox();
      const side = await summary.boundingBox();
      expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(side!.x);
      await expect(rows).toContainText('$500.00');
      await rows.focus();
      await page.keyboard.press('ArrowRight');
      await expect.poll(() => rows.evaluate(element => element.scrollLeft)).toBeGreaterThan(0);
      for (const name of ['Dining', 'Transportation']) {
        const action = rows.getByLabel('Actions for ' + name, { exact: true });
        await action.focus();
        await page.keyboard.press(name === 'Dining' ? 'Enter' : 'Space');
        await expect(action.locator('..').getByRole('link', { name: 'Edit', exact: true })).toBeInViewport();
        const archive = action.locator('..').getByRole('button', { name: 'Archive', exact: true });
        await expect(archive).toBeInViewport();
        await expect.poll(() => archive.evaluate(element => {
          const box = element.getBoundingClientRect();
          return element.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
        })).toBe(true);
        await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
        await page.keyboard.press('Escape');
      }
      await page.getByRole('button', { name: 'Add budget', exact: true }).filter({ visible: true }).click();
      const dialog = page.locator('#add-budget-dialog');
      await expect(dialog.getByLabel('Monthly amount')).toBeVisible();
      await dialog.getByRole('button', { name: 'Cancel', exact: true }).click();
    } else if (path.includes('categories')) {
      await expect(page.locator('#categories-heading')).toBeVisible();
      await expect(page.locator('main')).toContainText('Transportation');
      await page.locator('.category-rename > summary').first().click();
      await expect(page.getByRole('button', { name: 'Save', exact: true })).toBeVisible();
      await expect(page.getByRole('button', { name: 'Add category', exact: true })).toBeVisible();
      await expect(page.getByLabel('Match window (days)')).toBeVisible();
    } else {
      await expect(page.getByRole('region', { name: 'Audit events' })).toContainText('Member #1');
      await page.getByRole('region', { name: 'Audit events' }).focus();
      await page.keyboard.press('ArrowRight');
      await expect.poll(() => page.getByRole('region', { name: 'Audit events' }).evaluate(element => element.scrollLeft)).toBeGreaterThan(0);
      const lastColumn = page.getByRole('columnheader', { name: 'Event / run', exact: true });
      await lastColumn.scrollIntoViewIfNeeded();
      await expect(lastColumn).toBeInViewport();
      await page.getByRole('button', { name: 'Filter events', exact: true }).click();
      await expect(page.getByRole('heading', { name: 'Audit trail', exact: true })).toBeVisible();
      await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    }
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), { message: path + ' actions' }).toBe(true);
    expect(await page.evaluate(() => getComputedStyle(document.documentElement).fontSize)).toBe('32px');
  }
});

// #902: the Accounts table stays in its column at 1280 px with 200% root text, and the checked sort
// order is fully visible. Every reading waits for two equal samples, so a transient first layout
// cannot pass. Root text approximates zoom; it is not native zoom.
test('Accounts table and sort control fit at 1280 px with 200 percent text', async ({ page }, info) => {
  await signIn(page);
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.goto('/accounts/');
  await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
  await expect(page.locator('html')).toHaveAttribute('data-theme', info.project.use.colorScheme as string);
  expect(await settled(() => page.evaluate(() => document.documentElement.scrollWidth - innerWidth), 'page overflow')).toBeLessThanOrEqual(0);
  const list = page.getByRole('region', { name: 'Your accounts' });
  const side = page.getByRole('complementary', { name: 'Add an account and bank connections' });
  const layout = await settled(async () => {
    const [card, scroller, other] = await Promise.all([list.boundingBox(), list.getByRole('region', { name: 'Accounts table' }).boundingBox(), side.boundingBox()]);
    return { card, scroller, other };
  }, 'Accounts layout');
  const { card, scroller, other } = layout as { card: Box; scroller: Box; other: Box };
  // The table may scroll inside its region; that region stays inside the card.
  expect(scroller.x).toBeGreaterThanOrEqual(card.x - 0.5);
  expect(scroller.x + scroller.width).toBeLessThanOrEqual(card.x + card.width + 0.5);
  const overlaps = card.x < other.x + other.width && other.x < card.x + card.width && card.y < other.y + other.height && other.y < card.y + card.height;
  expect(overlaps, 'Accounts card overlaps the Add account column').toBe(false);
  const sort = await settled(() => page.locator('form[data-account-sort="accounts"]').evaluate(checkedSortLabel), 'sort control');
  expect(sort).toMatchObject({ label: 'Default order', textFits: true, inCard: true, inViewport: true });
  expect(await page.evaluate(() => getComputedStyle(document.documentElement).fontSize)).toBe('32px');
});

type Box = { x: number; y: number; width: number; height: number };
