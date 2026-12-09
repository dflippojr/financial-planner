import { test, expect, signIn, submit } from './fixtures';
import type { Page } from '@playwright/test';

// Issue #901: an entry that posts a form must fill its row of a row menu, so a tap on the empty
// right part of the row reaches the entry's button, as it does for a link entry such as Edit.
// Each menu is checked at 375 CSS px (the iPhone SE width): a hit test 6 px inside the right
// edge of every form row must land on that row's button, and the button must be at least as
// tall as a link entry in the same menu. Then a tap there runs the action.
test.use({ viewport: { width: 375, height: 667 } });

type Entry = { label: string; form: boolean; x: number; y: number; height: number; linkHeight: number; hitInside: boolean };

// Runs in the page: one entry per menu row that holds a link, a button or a form with a button.
function probeMenu(list: HTMLElement): Entry[] {
  const linkHeight = list.querySelector<HTMLElement>(':scope > li > a')?.getBoundingClientRect().height ?? 0;
  return [...list.querySelectorAll<HTMLElement>(':scope > li')].flatMap(li => {
    const row = li.querySelector<HTMLElement>(':scope > form, :scope > a, :scope > button');
    if (!row) return [];
    const control = row.matches('form') ? row.querySelector<HTMLElement>('button') : row;
    if (!control) return [];
    const box = li.getBoundingClientRect();
    const x = box.right - 6;
    const y = box.top + box.height / 2;
    const hit = document.elementFromPoint(x, y);
    return [{
      label: (control.textContent ?? '').trim().replace(/\s+/g, ' '),
      form: row.matches('form'),
      x,
      y,
      height: control.getBoundingClientRect().height,
      linkHeight,
      hitInside: hit !== null && control.contains(hit),
    }];
  });
}

// Opens one row menu unless it is already open, and returns its list. The toggle is the visible
// one: Budgets renders two layouts.
async function openMenu(page: Page, toggle: string) {
  const summary = page.getByLabel(toggle, { exact: true }).filter({ visible: true }).first();
  const details = summary.locator('..');
  if ((await details.getAttribute('open')) === null) {
    await summary.scrollIntoViewIfNeeded();
    await summary.click();
  }
  const list = details.locator('.row-menu-list');
  await expect(list).toBeVisible();
  return list;
}

// Opens the menu and asserts its form entries (by label) and that each form row fills its row.
async function expectFormRows(page: Page, toggle: string, formLabels: string[]) {
  const list = await openMenu(page, toggle);
  const entries = await list.evaluate(probeMenu);
  expect(entries.filter(entry => entry.form).map(entry => entry.label), 'form entries in ' + toggle).toEqual(formLabels);
  const problems = entries.filter(entry => entry.form).flatMap(entry => {
    const found: string[] = [];
    if (!entry.hitInside) found.push(`${entry.label}: a tap 6 px inside the row's right edge misses its button`);
    // Half a pixel allows sub-pixel layout rounding (a 32.9996px button against a 32.9997px link).
    if (entry.height < entry.linkHeight - 0.5) found.push(`${entry.label}: button ${entry.height}px tall, link entry ${entry.linkHeight}px`);
    return found;
  });
  expect(problems, 'form rows that do not fill their menu row in ' + toggle).toEqual([]);
  return list;
}

// Taps the right edge of one form row with the mouse and waits for the form's page load.
async function tapFormRow(page: Page, toggle: string, label: string) {
  const list = await openMenu(page, toggle);
  const entry = (await list.evaluate(probeMenu)).find(candidate => candidate.label === label && candidate.form);
  expect(entry, label + ' form entry in ' + toggle).toBeDefined();
  await Promise.all([
    page.waitForEvent('framenavigated', { predicate: frame => frame === page.mainFrame() }),
    page.mouse.click(entry!.x, entry!.y),
  ]);
  await page.waitForLoadState('domcontentloaded');
}

const goalForm = (page: Page) => page.locator('form').filter({ has: page.getByRole('button', { name: 'Add goal', exact: true }) });

test('Savings goal menu: Mark complete, Reopen, Archive and Unarchive fill their rows and run on a tap at the right edge', async ({ page }) => {
  await signIn(page);
  await page.goto('/planning/goals/');
  await goalForm(page).getByLabel('Name', { exact: true }).fill('Synthetic row goal');
  await goalForm(page).getByLabel('Target amount').fill('1200.00');
  await submit(page, goalForm(page).getByRole('button', { name: 'Add goal', exact: true }));
  const toggle = 'Actions for Synthetic row goal';
  await expectFormRows(page, toggle, ['Mark complete', 'Archive']);
  await tapFormRow(page, toggle, 'Mark complete');
  await expectFormRows(page, toggle, ['Reopen', 'Archive']);
  await tapFormRow(page, toggle, 'Archive');
  await expectFormRows(page, toggle, ['Reopen', 'Unarchive']);
  await tapFormRow(page, toggle, 'Reopen');
  await expectFormRows(page, toggle, ['Mark complete', 'Unarchive']);
  await tapFormRow(page, toggle, 'Unarchive');
  await expectFormRows(page, toggle, ['Mark complete', 'Archive']);
});

test('Planned item menu: Disable and Enable fill their rows and run on a tap at the right edge', async ({ page }) => {
  await signIn(page);
  await page.goto('/planning/items/');
  const add = page.locator('#add-item form');
  await add.getByLabel('Name', { exact: true }).fill('Synthetic row item');
  await add.getByLabel('Kind', { exact: true }).selectOption('expense');
  await add.getByLabel('Amount', { exact: true }).fill('12.00');
  await add.getByLabel('Start date', { exact: true }).fill('2027-01-15');
  await add.getByLabel('Cadence', { exact: true }).selectOption('monthly');
  await submit(page, add.getByRole('button', { name: 'Add item', exact: true }));
  const toggle = 'Actions for Synthetic row item';
  await expectFormRows(page, toggle, ['Disable']);
  await tapFormRow(page, toggle, 'Disable');
  await expectFormRows(page, toggle, ['Enable']);
  await tapFormRow(page, toggle, 'Enable');
  await expectFormRows(page, toggle, ['Disable']);
});

test('Account menu: Make lent and Make private fill their rows and run on a tap at the right edge', async ({ page }) => {
  await signIn(page);
  await page.goto('/accounts/');
  const toggle = 'More actions for Synthetic Investment';
  await expectFormRows(page, toggle, ['Make private', 'Make lent']);
  await tapFormRow(page, toggle, 'Make lent');
  await expectFormRows(page, toggle, ['Make private']);
  await tapFormRow(page, toggle, 'Make private');
  const list = await expectFormRows(page, toggle, []);
  await expect(list.getByText('Sharing', { exact: true })).toBeVisible();
});

test('Budget menu, the reference pattern: its form entries fill their rows', async ({ page }) => {
  await signIn(page);
  await page.goto('/planning/budgets/');
  await expectFormRows(page, 'Actions for Dining', ['Turn rollover on', 'Archive']);
});
