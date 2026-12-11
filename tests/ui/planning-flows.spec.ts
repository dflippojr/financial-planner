import { test, expect, signIn, audit, submit, noOverflow } from './fixtures';
import type { Page } from '@playwright/test';

// Journeys from the 2026-12-08 UI pass (#900) that the older specs did not cover:
// savings goals, manual transactions, account balances and net worth, account sort,
// and recurring series created from charges. Each test gets a fresh instance.
const main = (page: Page) => page.locator('main');
const goalForm = (page: Page) => page.locator('form').filter({ has: page.getByRole('button', { name: 'Add goal', exact: true }) });
// Today in the app's zone (settings.py defaults to America/New_York; ui_instance.py strips TZ).
const today = () => new Intl.DateTimeFormat('en-CA', { timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit' }).format(new Date());
const idFrom = async (page: Page, selector: string, pattern: RegExp) => {
  const href = await page.locator(selector).first().getAttribute('href');
  const match = href?.match(pattern);
  expect(match, selector + ' link').toBeTruthy();
  return match![1];
};

test.beforeEach(async ({ page }) => { await signIn(page); });

test('Savings goal validates, persists, archives through its row menu, and is audited (#853)', async ({ page }) => {
  await page.goto('/planning/goals/');
  await expect(main(page)).toContainText('No savings goals yet.');
  const form = goalForm(page);
  await form.getByLabel('Name', { exact: true }).fill('Synthetic emergency fund');
  await form.getByLabel('Target amount').fill('-5');
  await submit(page, form.getByRole('button', { name: 'Add goal', exact: true }));
  // A rejected value re-renders the form with the error and keeps what was typed.
  await expect(goalForm(page)).toContainText('Ensure this value is greater than or equal to 0.01.');
  await expect(goalForm(page).getByLabel('Name', { exact: true })).toHaveValue('Synthetic emergency fund');
  await expect(main(page)).toContainText('No savings goals yet.');
  await goalForm(page).getByLabel('Target amount').fill('1200.00');
  await goalForm(page).getByLabel('Target date').fill('2027-12-01');
  await submit(page, goalForm(page).getByRole('button', { name: 'Add goal', exact: true }));
  await page.reload();
  const card = main(page).locator('li.card').filter({ hasText: 'Synthetic emergency fund' });
  await expect(card).toContainText('Private');
  await expect(card).toContainText('$0.00');
  await expect(card).toContainText('of $1,200.00');
  await expect(card).toContainText('Target date 2027-12-01');
  await expect(card).toContainText('$1,200.00 remaining');
  const id = await idFrom(page, 'a[href^="/planning/goals/"][href$="/edit/"]', /\/planning\/goals\/(\d+)\/edit\//);
  const toggle = page.getByLabel('Actions for Synthetic emergency fund', { exact: true });
  await toggle.click();
  await submit(page, toggle.locator('..').getByRole('button', { name: 'Archive', exact: true }));
  await page.reload();
  await expect(card).toContainText('Archived');
  await page.getByLabel('Actions for Synthetic emergency fund', { exact: true }).click();
  await expect(page.getByLabel('Actions for Synthetic emergency fund', { exact: true }).locator('..').getByRole('button', { name: 'Unarchive', exact: true })).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(page.getByLabel('Actions for Synthetic emergency fund', { exact: true })).toBeFocused();
  await audit(page, 'record_created', 'goal', id);
  await audit(page, 'record_archived', 'goal', id);
});

test('Manual transaction adds an exact outflow to Activity and is audited', async ({ page }) => {
  await page.goto('/transactions/add/');
  await expect(page.getByRole('heading', { name: 'Add transaction', exact: true })).toBeVisible();
  await main(page).getByLabel('Account', { exact: true }).selectOption({ label: 'Synthetic Checking' });
  await main(page).getByLabel('Date', { exact: true }).fill(today());
  await main(page).getByLabel('Amount', { exact: true }).fill('12.34');
  await main(page).getByLabel('Description', { exact: true }).fill('Synthetic cash coffee');
  await main(page).getByLabel('Category', { exact: true }).selectOption({ label: 'Dining' });
  await submit(page, page.getByRole('button', { name: 'Add transaction', exact: true }));
  await expect(page).toHaveURL(/\/transactions\/$/);
  await expect(main(page)).toContainText('Transaction added.');
  await page.reload();
  const row = main(page).locator('tr').filter({ hasText: 'Synthetic cash coffee' });
  await expect(row).toHaveCount(1);
  await expect(row).toContainText('−$12.34');
  await expect(row).toContainText('Synthetic Checking');
  await expect(row).toContainText('Dining');
  const id = await idFrom(page, 'main tr:has-text("Synthetic cash coffee") a[href$="/edit/"]', /\/transactions\/(\d+)\/edit\//);
  await audit(page, 'record_created', 'transaction', id);
});

test('Recorded balance replaces the Net worth empty state; performance shows a dash until two statements (#855, #856)', async ({ page }) => {
  await page.goto('/net-worth/');
  await expect(main(page)).toContainText('No balances yet.');
  await page.goto('/accounts/');
  const balances = await main(page).locator('tr').filter({ hasText: 'Synthetic Investment' }).locator('a[href$="/balances/"]').first().getAttribute('href');
  expect(balances).toMatch(/^\/accounts\/\d+\/balances\/$/);
  await page.goto(balances!);
  await expect(page.getByRole('heading', { name: 'Record balance', exact: true })).toBeVisible();
  const performance = main(page).locator('section, div').filter({ has: page.getByRole('heading', { name: 'Performance', exact: true }) }).last();
  await expect(performance).toContainText('Fewer than two statement entries recorded.');
  await expect(performance).not.toContainText('None');
  await page.getByLabel('Date', { exact: true }).fill(today());
  await page.getByLabel('Amount', { exact: true }).fill('10000.00');
  await page.getByLabel('Net contributions this period').fill('100.00');
  await submit(page, page.getByRole('button', { name: 'Record balance', exact: true }));
  await page.reload();
  const row = main(page).locator('table tr').filter({ hasText: today() });
  await expect(row).toContainText('+$10,000.00');
  await expect(row).toContainText('+$100.00');
  const id = await idFrom(page, 'main table a[href*="/balances/"][href$="/edit/"]', /\/balances\/(\d+)\/edit\//);
  await page.goto('/net-worth/');
  await expect(main(page)).not.toContainText('No balances yet.');
  await expect(main(page)).toContainText('Current net worth');
  await expect(main(page)).toContainText('+$10,000.00');
  await audit(page, 'record_created', 'balance', id);
});

test('Account sort within a type persists across reload (#655)', async ({ page }) => {
  await page.goto('/accounts/');
  const add = page.locator('form').filter({ has: page.getByRole('button', { name: 'Add account', exact: true }) });
  await add.getByLabel('Name', { exact: true }).fill('AAA Synthetic Cash');
  await add.getByLabel('Type', { exact: true }).selectOption({ label: 'Checking' });
  await submit(page, add.getByRole('button', { name: 'Add account', exact: true }));
  await page.goto('/accounts/');
  const names = async () => (await main(page).locator('table tbody tr td:first-child').allTextContents()).map(text => text.trim().split(/\s{2,}|\n/)[0]).filter(Boolean);
  for (const [label, order] of [['Name A–Z', ['AAA Synthetic Cash', 'Synthetic Checking']], ['Name Z–A', ['Synthetic Checking', 'AAA Synthetic Cash']]] as const) {
    await page.getByRole('group', { name: 'Sort within each type' }).getByRole('radio', { name: label, exact: true }).check();
    await submit(page, page.getByRole('button', { name: 'Sort', exact: true }));
    await page.reload();
    await expect(page.getByRole('group', { name: 'Sort within each type' }).getByRole('radio', { name: label, exact: true })).toBeChecked();
    const listed = await names();
    expect(listed.filter(name => (order as readonly string[]).includes(name)), label).toEqual([...order]);
  }
  await page.goto('/settings/audit/?action=account_created');
  await expect(page.locator('tbody tr').filter({ hasText: 'Member #1' }).first()).toContainText('Succeeded');
});

test('Recurring series created from two charges is confirmed with a next charge and audited', async ({ page }) => {
  await page.goto('/recurring/');
  await expect(main(page)).toContainText('No confirmed recurring charges.');
  await page.getByRole('link', { name: 'Create series from charges', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Create recurring series', exact: true })).toBeVisible();
  await page.getByLabel('Name', { exact: true }).fill('Synthetic metro pass');
  await page.getByLabel('Cadence').selectOption('monthly');
  await page.getByRole('checkbox', { name: /Metro pass/ }).check();
  await page.getByRole('checkbox', { name: /Shell Oil 5741/ }).check();
  await submit(page, page.getByRole('button', { name: 'Preview series', exact: true }));
  await expect(main(page)).toContainText('Preview');
  await expect(main(page)).toContainText('Synthetic metro pass');
  await submit(page, page.getByRole('button', { name: 'Create series', exact: true }));
  await page.goto('/recurring/');
  await page.reload();
  const row = main(page).locator('tr').filter({ hasText: 'Synthetic metro pass' }).first();
  await expect(row).toContainText('2 charges');
  await expect(row).toContainText('Next charge');
  await expect(main(page)).not.toContainText('No confirmed recurring charges.');
  await expect(main(page)).toContainText('Synthetic metro pass');
  const id = await idFrom(page, 'main a[href^="/recurring/"][href$="/note/"]', /\/recurring\/(\d+)\/note\//);
  await audit(page, 'recurring_added', 'recurring', id);
});

test('Planning, entry and balance pages added since the first pass reflow at 320/375/768/1440', async ({ page }, info) => {
  test.setTimeout(180_000);
  // Give the goals and balances pages content, so cards and tables are measured, not empty states.
  await page.goto('/planning/goals/');
  await goalForm(page).getByLabel('Name', { exact: true }).fill('Synthetic reflow goal with a longer name than usual');
  await goalForm(page).getByLabel('Target amount').fill('987654.32');
  await submit(page, goalForm(page).getByRole('button', { name: 'Add goal', exact: true }));
  await page.goto('/accounts/');
  const balances = await main(page).locator('tr').filter({ hasText: 'Synthetic Investment' }).locator('a[href$="/balances/"]').first().getAttribute('href');
  await page.goto(balances!);
  await page.getByLabel('Date', { exact: true }).fill(today());
  await page.getByLabel('Amount', { exact: true }).fill('1234567.89');
  await submit(page, page.getByRole('button', { name: 'Record balance', exact: true }));
  const pages = [
    ['Add transaction', '/transactions/add/'], ['Create recurring series', '/recurring/create/'],
    ['Savings goals with a card', '/planning/goals/'], ['Funding plan', '/planning/goals/plan/'],
    ['Monthly set-asides', '/planning/goals/set-asides/'], ['Import a wishlist', '/planning/goals/import/'],
    ['Debt payoff', '/planning/debts/'], ['Sheet comparison', '/planning/sheet-comparison/'],
    ['Record balance with a row', balances!], ['Net worth with a balance', '/net-worth/'],
    ['Settings index', '/settings/'],
  ];
  for (const [name, path] of pages) {
    await page.setViewportSize({ width: 1440, height: 900 });
    const response = await page.goto(path);
    expect(response!.status(), name).toBe(200);
    await expect(page.locator('main h1').first()).toBeVisible();
    await expect(page.locator('html')).toHaveAttribute('data-theme', info.project.use.colorScheme as string);
    for (const width of [320, 375, 768, 1440]) {
      await page.setViewportSize({ width, height: 900 });
      await noOverflow(page, width);
    }
  }
});
