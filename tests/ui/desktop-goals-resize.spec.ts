import { test, expect, signIn, submit } from './fixtures';

// 2026-12-08 pass (#900): a partly filled Add savings goal form and a goal's row menu
// survive 1440 -> 768 -> 375 -> 1440 without a reload.
test('Live resize keeps a partial savings goal form and a working goal row menu', async ({ page }) => {
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('console', message => { if (message.type() === 'error') errors.push(message.text()); });
  await signIn(page);
  await page.goto('/planning/goals/');
  const form = () => page.locator('form').filter({ has: page.getByRole('button', { name: 'Add goal', exact: true }) });
  await form().getByLabel('Name', { exact: true }).fill('Synthetic menu goal');
  await form().getByLabel('Target amount').fill('50.00');
  await submit(page, form().getByRole('button', { name: 'Add goal', exact: true }));
  const name = form().getByLabel('Name', { exact: true });
  const amount = form().getByLabel('Target amount');
  const scope = form().getByLabel('Scope');
  await name.fill('Synthetic resize goal');
  await scope.selectOption('household');
  await amount.fill('77.00');
  await amount.focus();
  const url = page.url();
  for (const width of [1440, 768, 375, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await expect.poll(() => page.evaluate(() => innerWidth)).toBe(width);
    await expect(name).toHaveValue('Synthetic resize goal');
    await expect(scope).toHaveValue('household');
    await expect(amount).toHaveValue('77.00');
    await expect(amount).toBeFocused();
    await expect(page).toHaveURL(url);
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  }
  const toggle = page.getByLabel('Actions for Synthetic menu goal', { exact: true });
  const edit = toggle.locator('..').getByRole('link', { name: 'Edit', exact: true });
  await toggle.click();
  for (const width of [375, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await expect(edit).toBeVisible();
    const box = await edit.boundingBox();
    expect(box!.x >= 0 && box!.x + box!.width <= width, 'menu inside the viewport at ' + width).toBe(true);
  }
  await page.keyboard.press('Escape');
  await expect(edit).toBeHidden();
  await expect(toggle).toBeFocused();
  // An outside click after the resize leaves no stale menu open over the page.
  await toggle.click();
  await expect(edit).toBeVisible();
  await page.getByRole('heading', { name: 'Savings goals', exact: true }).click();
  await expect(edit).toBeHidden();
  await expect(name).toHaveValue('Synthetic resize goal');
  expect(errors).toEqual([]);
});
