import { test, expect, signIn, submit, settled, checkedSortLabel } from './fixtures';

// Independent verify on PR #916 (#902): once the layout settles, the selected sort order must be
// fully visible at 1280 px (desktop) and 320 px (phone) with 200% root text. The verifier's
// version measured a <select>; no select can show "Balance high→low" at 320 px, so the control is
// now a radio group and this measures the checked radio's label, after two equal samples.
test('sort control shows every selected order at 1280 px and 320 px with 200 percent text', async ({ page }, info) => {
  await signIn(page);
  await page.setViewportSize(info.project.name.startsWith('phone') ? { width: 320, height: 667 } : { width: 1280, height: 900 });
  const form = page.locator('form[data-account-sort="accounts"]');
  for (const label of ['Default order', 'Name A–Z', 'Name Z–A', 'Balance high→low', 'Balance low→high']) {
    await page.goto('/accounts/');
    await form.getByRole('radio', { name: label, exact: true }).check();
    await submit(page, form.getByRole('button', { name: 'Sort', exact: true }));
    await page.goto('/accounts/');
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    const state = await settled(() => form.evaluate(checkedSortLabel), label);
    expect(state, label).toMatchObject({ label, textFits: true, inCard: true, inViewport: true });
    expect(parseFloat(state.fontSize!), label + ' keeps enlarged text').toBeGreaterThanOrEqual(28);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), label).toBe(true);
  }
  // The Connections card's title no longer breaks mid-word at 1280 px ("Connecti / ons" at
  // e6712f6): its icons wrap instead. At 320 px the word alone is wider than the card, so it may
  // break there, but it never overflows.
  const title = page.getByRole('complementary', { name: 'Add an account and bank connections' }).getByText('Connections', { exact: true });
  const lines = await settled(() => title.evaluate(element => {
    const range = document.createRange();
    range.selectNodeContents(element);
    return { lines: new Set([...range.getClientRects()].map(rect => Math.round(rect.top))).size, fits: element.scrollWidth <= element.clientWidth };
  }), 'Connections title');
  expect(lines).toMatchObject(info.project.name.startsWith('phone') ? { fits: true } : { lines: 1, fits: true });
});
