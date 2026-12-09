import { test, expect, signIn, submit } from './fixtures';
import type { Page } from '@playwright/test';

// Stale balance flags (#860): a manual balance more than 45 days old carries a "Stale"
// badge with its date on Accounts and on Net worth's By account panel, and the Current
// net worth figure notes it; recording a current balance clears both. Synthetic seed only.
const main = (page: Page) => page.locator('main');
// Dates in the app's zone (settings.py defaults to America/New_York; ui_instance.py strips TZ).
const isoDaysAgo = (days: number) => new Intl.DateTimeFormat('en-CA', { timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit' })
  .format(new Date(Date.now() - days * 86_400_000));

test.beforeEach(async ({ page }) => { await signIn(page); });

async function recordBalance(page: Page, href: string, day: string, amount: string) {
  await page.goto(href);
  await page.getByLabel('Date', { exact: true }).fill(day);
  await page.getByLabel('Amount', { exact: true }).fill(amount);
  await submit(page, page.getByRole('button', { name: 'Record balance', exact: true }));
}

test('A manual balance older than 45 days is badged on Accounts and Net worth until a current one is recorded (#860)', async ({ page }) => {
  // 50 days keeps a margin over the 45-day threshold if the run crosses midnight.
  const old = isoDaysAgo(50);
  await page.goto('/accounts/');
  const balances = await main(page).locator('tr').filter({ hasText: 'Synthetic Investment' }).locator('a[href$="/balances/"]').first().getAttribute('href');
  expect(balances).toMatch(/^\/accounts\/\d+\/balances\/$/);
  await recordBalance(page, balances!, old, '10000.00');

  await page.goto('/accounts/');
  const row = main(page).locator('tr').filter({ hasText: 'Synthetic Investment' });
  await expect(row.locator('[data-stale-badge]:visible')).toHaveText(`Stale · ${old}`);
  await expect(main(page).locator('[data-stale-badge]:visible')).toHaveCount(1);

  await page.goto('/net-worth/');
  await expect(main(page).locator('[data-stale-note]')).toContainText('Includes 1 stale balance');
  const panel = page.locator('section[aria-labelledby="net-worth-accounts"]');
  await expect(panel.locator('li').filter({ hasText: 'Synthetic Investment' }).locator('[data-stale-badge]')).toHaveText(`Stale · ${old}`);

  await recordBalance(page, balances!, isoDaysAgo(0), '10100.00');
  await page.goto('/accounts/');
  await expect(main(page).locator('[data-stale-badge]')).toHaveCount(0);
  await page.goto('/net-worth/');
  await expect(main(page)).toContainText('Current net worth');
  await expect(main(page).locator('[data-stale-note]')).toHaveCount(0);
  await expect(main(page).locator('[data-stale-badge]')).toHaveCount(0);
});
