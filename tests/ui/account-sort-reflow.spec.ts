import { test, expect, signIn, submit } from './fixtures';

// Independent verify on PR #916 (#902): the selected sort option must fit once layout settles.
test('sort select shows every selected option at 1280 px with 200 percent text', async ({ page }, info) => {
  await signIn(page);
  await page.setViewportSize(info.project.name.startsWith('phone') ? { width: 320, height: 667 } : { width: 1280, height: 900 });
  await page.goto('/accounts/');
  await page.locator('#accounts-sort').selectOption('balance_desc');
  await submit(page, page.locator('form[data-account-sort]').getByRole('button', { name: 'Sort', exact: true }));
  await page.goto('/accounts/');
  await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
  await page.waitForTimeout(1000); // let layout settle; a first-sample poll sees a transient 424 px select
  const fits = await page.locator('#accounts-sort').evaluate((el: HTMLSelectElement) => {
    const s = getComputedStyle(el);
    const c = document.createElement('canvas').getContext('2d')!;
    c.font = s.fontWeight + ' ' + s.fontSize + ' ' + s.fontFamily;
    return el.clientWidth - parseFloat(s.paddingLeft) - parseFloat(s.paddingRight) >= c.measureText(el.selectedOptions[0].text).width;
  });
  expect(fits, 'Balance high→low fits in the select').toBe(true);
});
