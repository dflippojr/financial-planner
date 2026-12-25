import { test, expect, signIn, submit, openShellCorrection, settled } from './fixtures';
import type { Page } from '@playwright/test';

// Each section of the transaction edit page saves on its own and reloads the page (#941).
const dialog = (page: Page) => page.getByRole('dialog', { name: 'Some changes are not saved' });
const lost = (page: Page) => dialog(page).getByRole('listitem');
const categoryForm = (page: Page) => page.locator('form[action$="/category/"]');
const saveCategory = (page: Page) => page.getByRole('button', { name: 'Save category', exact: true });
const note = (page: Page) => page.getByLabel('Note', { exact: true });

test('Saving the category warns about a typed note, by keyboard, and going back keeps both (#941)', async ({ page }) => {
  await signIn(page);
  const edit = await openShellCorrection(page);
  await note(page).fill('Synthetic unsaved note');
  await categoryForm(page).getByLabel('Category', { exact: true }).selectOption({ label: 'Transportation' });
  await saveCategory(page).focus();
  await page.keyboard.press('Enter');

  await expect(dialog(page)).toBeVisible();
  await expect(lost(page)).toHaveText(['Note and tags: Note']);
  // Focus moves into the dialog and its description is what a screen reader reads out.
  await expect(dialog(page).getByRole('button', { name: 'Go back', exact: true })).toBeFocused();
  await expect(dialog(page)).toHaveAccessibleDescription(/will be lost: Note and tags: Note$/);

  await page.keyboard.press('Escape');
  await expect(dialog(page)).toBeHidden();
  await expect(saveCategory(page)).toBeFocused();
  await expect(note(page)).toHaveValue('Synthetic unsaved note');
  await expect(categoryForm(page).locator('option:checked')).toHaveText('Transportation');

  // Going on saves the category and gives up the note, as the dialog said.
  await page.keyboard.press('Enter');
  await expect(dialog(page)).toBeVisible();
  const goOn = dialog(page).getByRole('button', { name: 'Continue without them', exact: true });
  await goOn.focus();
  await Promise.all([page.waitForEvent('framenavigated', { predicate: frame => frame === page.mainFrame() }), page.keyboard.press('Enter')]);
  await page.goto(edit);
  await expect(categoryForm(page).locator('option:checked')).toHaveText('Transportation');
  await expect(note(page)).toHaveValue('');
});

test('The warning names every other section with typed input, and a refused section too (#941)', async ({ page }) => {
  await signIn(page);
  await openShellCorrection(page);
  await page.getByLabel('Description', { exact: true }).fill('Synthetic unsaved description');
  await page.getByLabel('Receipt photo or PDF').setInputFiles('tests/fixtures/ui-pass/synthetic-receipt.png');
  await page.getByLabel('Create tag', { exact: true }).fill('synthetic-unsaved');
  await page.getByLabel('Part 1 amount', { exact: true }).fill('-20.00');
  await saveCategory(page).click();
  await expect(lost(page)).toHaveText([
    'Correction: Description', 'Receipt: Receipt photo or PDF', 'Note and tags: Create tag', 'Split: Part 1 amount',
  ]);
  await dialog(page).getByRole('button', { name: 'Go back', exact: true }).click();
  await expect(page.getByLabel('Description', { exact: true })).toHaveValue('Synthetic unsaved description');

  // A split the server refuses comes back filled in, still unsaved.
  await page.reload();
  const split = page.locator('#split-form');
  for (const part of [1, 2]) {
    await split.getByLabel(`Part ${part} category`, { exact: true }).selectOption({ label: 'Transportation' });
    await split.getByLabel(`Part ${part} amount`, { exact: true }).fill('-20.00');
  }
  await submit(page, split.getByRole('button', { name: 'Save split', exact: true }));
  await expect(split.getByRole('alert')).toBeVisible();
  await saveCategory(page).click();
  await expect(lost(page)).toHaveText(['Split']);
});

// The deposit's edit page with a purchase chosen under "Link a refund"; the choice is only in the address and a hidden field.
async function chooseRefundPurchase(page: Page) {
  await page.goto('/transactions/');
  await page.getByRole('link', { name: /Payroll deposit$/ }).filter({ visible: true }).first().click();
  await expect(page.getByRole('heading', { name: 'Correct transaction', exact: true })).toBeVisible();
  const edit = new URL(page.url()).pathname;
  await page.goto(edit + '?refund_search=Shell');
  await submit(page, purchaseLink(page));
  await expect(page.getByRole('button', { name: 'Link refund', exact: true })).toBeVisible();
  return edit;
}
const purchaseLink = (page: Page) => page.getByRole('link', { name: /Shell Oil 5741 · / });
const searchText = (page: Page) => page.getByLabel('Purchase description', { exact: true });
const searchButton = (page: Page) => page.getByRole('button', { name: 'Search purchases', exact: true });

test('Saving the category warns about a selected refund purchase (#941)', async ({ page }) => {
  await signIn(page);
  await chooseRefundPurchase(page);
  await categoryForm(page).getByLabel('Category', { exact: true }).selectOption({ index: 1 });
  await saveCategory(page).click();
  await expect(dialog(page)).toBeVisible();
  await expect(lost(page)).toHaveText(['Link a refund: Selected purchase']);
  await dialog(page).getByRole('button', { name: 'Go back', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Link refund', exact: true })).toBeVisible();

  await note(page).fill('Synthetic unsaved note');
  await saveCategory(page).click();
  await expect(lost(page)).toHaveText(['Note and tags: Note', 'Link a refund: Selected purchase']);
});

test('Typed purchase search text is named, and a search that ran is not (#941)', async ({ page }) => {
  await signIn(page);
  const edit = await chooseRefundPurchase(page);
  await page.goto(edit);
  await searchText(page).fill('Shell');
  await saveCategory(page).click();
  await expect(lost(page)).toHaveText(['Link a refund: Purchase description']);
  await dialog(page).getByRole('button', { name: 'Go back', exact: true }).click();
  await submit(page, searchButton(page));
  await expect(purchaseLink(page)).toBeVisible();
  await submit(page, saveCategory(page));
  await expect(page).toHaveURL(new RegExp(edit + '$'));
});

test('Link a refund never warns about itself (#941)', async ({ page }) => {
  await signIn(page);
  const edit = await chooseRefundPurchase(page);
  // Searching again and choosing again replace the selected purchase on purpose.
  await searchText(page).fill('Shell');
  await submit(page, searchButton(page));
  await submit(page, purchaseLink(page));
  await searchText(page).fill('Synthetic other search');
  await submit(page, page.getByRole('button', { name: 'Link refund', exact: true }));
  await expect(page.getByText('This refund is linked to a purchase on')).toBeVisible();
  await expect(page).toHaveURL(new RegExp(edit + '$'));
});

test('Choosing a refund purchase warns about a typed note (#941)', async ({ page }) => {
  await signIn(page);
  const edit = await chooseRefundPurchase(page);
  await page.goto(edit + '?refund_search=Shell');
  await note(page).fill('Synthetic unsaved note');
  await purchaseLink(page).click();
  await expect(lost(page)).toHaveText(['Note and tags: Note']);
  await page.keyboard.press('Escape');
  await expect(note(page)).toHaveValue('Synthetic unsaved note');
  await searchButton(page).click();
  await expect(lost(page)).toHaveText(['Note and tags: Note']);
  await page.keyboard.press('Escape');
  await purchaseLink(page).click();
  await submit(page, dialog(page).getByRole('button', { name: 'Continue without them', exact: true }));
  await expect(page).toHaveURL(/\?original=\d+$/);
});

test('One changed section saves without a warning (#941)', async ({ page }) => {
  await signIn(page);
  const edit = await openShellCorrection(page);
  await note(page).fill('Synthetic saved note');
  await submit(page, page.getByRole('button', { name: 'Save note and tags', exact: true }));
  await page.goto(edit);
  await expect(note(page)).toHaveValue('Synthetic saved note');
  await categoryForm(page).getByLabel('Category', { exact: true }).selectOption({ label: 'Transportation' });
  await submit(page, saveCategory(page));
  await expect(categoryForm(page).locator('option:checked')).toHaveText('Transportation');
});

test('The warning fits with 200% text (#941)', async ({ page }) => {
  await signIn(page);
  await openShellCorrection(page);
  await note(page).fill('Synthetic unsaved note');
  await page.evaluate(() => { document.documentElement.style.fontSize = '32px'; });
  await saveCategory(page).click();
  for (const name of ['Go back', 'Continue without them']) {
    const button = dialog(page).getByRole('button', { name, exact: true });
    await button.scrollIntoViewIfNeeded();
    const box = await settled(() => button.evaluate(element => {
      const own = element.getBoundingClientRect();
      const card = element.closest('.modal-box')!.getBoundingClientRect();
      return { left: own.left - card.left, right: card.right - own.right, width: innerWidth - own.right, clipped: element.scrollWidth - element.clientWidth };
    }));
    expect(box.left, name).toBeGreaterThanOrEqual(0);
    expect(box.right, name).toBeGreaterThanOrEqual(0);
    expect(box.width, name).toBeGreaterThanOrEqual(0);
    expect(box.clipped, name).toBeLessThanOrEqual(1);
    await expect(button).toBeInViewport();
  }
});

test.describe('without JavaScript', () => {
  test.use({ javaScriptEnabled: false });
  test('each section still saves on its own (#941)', async ({ page }) => {
    await signIn(page);
    await page.goto('/transactions/');
    await page.getByRole('link', { name: /^(Correct )?Shell Oil 5741$/ }).filter({ visible: true }).click();
    await note(page).fill('Synthetic unsaved note');
    await categoryForm(page).getByLabel('Category', { exact: true }).selectOption({ label: 'Transportation' });
    await submit(page, saveCategory(page));
    await expect(categoryForm(page).locator('option:checked')).toHaveText('Transportation');
    await expect(note(page)).toHaveValue('');
    await expect(page.locator('#unsaved-sections')).toBeHidden();
  });
});
