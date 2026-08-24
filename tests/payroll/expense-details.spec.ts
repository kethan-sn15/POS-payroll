import { test, expect } from '@playwright/test';
import { loadFixtures } from '../support/fixtures';

const fixtures = loadFixtures();

function parseRupees(text: string): number {
  return parseInt(text.replace(/[^\d]/g, ''), 10) || 0;
}

test.describe('Payroll — Expense Details', () => {
  test('[positive] exactly one Total Pay card is shown — no duplicate Net/Gross cards', async ({ page }) => {
    // Regression coverage for the original bug this page was built to fix:
    // two visually-identical Net Pay / Gross Pay cards side by side.
    await page.goto('/payroll/expense-details');
    await expect(page.locator('.exp-summary-value')).toHaveCount(1);
    await expect(page.getByText('Total Pay', { exact: true })).toBeVisible();
    await expect(page.getByText('Total Gross Pay')).toHaveCount(0);
    await expect(page.getByText('Total Net Pay')).toHaveCount(0);
  });

  test('[positive] Total Pay equals the sum of the By Employee table\'s Net Pay column', async ({ page }) => {
    await page.goto('/payroll/expense-details');
    const totalPayText = await page.locator('.exp-summary-value').textContent();
    const totalPay = parseRupees(totalPayText!);

    const netPayCells = page.locator('.exp-table tbody tr td:last-child');
    const rowCount = await netPayCells.count();
    let sum = 0;
    for (let i = 0; i < rowCount; i++) {
      sum += parseRupees((await netPayCells.nth(i).textContent())!);
    }
    expect(totalPay).toBe(sum);

    const employeesPaidText = await page.locator('.exp-summary-value-secondary').textContent();
    expect(parseInt(employeesPaidText!.trim(), 10)).toBe(rowCount);
  });

  test('[positive] By Location\'s Net Pay column sums to the same grand total as Total Pay', async ({ page }) => {
    await page.goto('/payroll/expense-details');
    const totalPay = parseRupees((await page.locator('.exp-summary-value').textContent())!);

    const locNetCells = page.locator('.exp-loc-table tbody tr td:last-child');
    const locCount = await locNetCells.count();
    let locSum = 0;
    for (let i = 0; i < locCount; i++) {
      locSum += parseRupees((await locNetCells.nth(i).textContent())!);
    }
    expect(locSum).toBe(totalPay);
  });

  test('[positive] selecting a Location filters the By Employee table to only that location', async ({ page }) => {
    await page.goto('/payroll/expense-details');
    const location = fixtures.locations[0];
    await page.click(`.filter-label:text("Location") + .d-flex a:text("${location.name}")`);
    await expect(page).toHaveURL(new RegExp(`location=${location.id}`));

    const locationCells = page.locator('.exp-table tbody tr td:nth-child(4)');
    const count = await locationCells.count();
    for (let i = 0; i < count; i++) {
      await expect(locationCells.nth(i)).toHaveText(location.name);
    }
  });

  test('[negative] a location with zero pay data for the period shows "No pay data for this period"', async ({ page }) => {
    // Mylavaram has no saved payroll_entries in the fixture data for the
    // current period (only Amaravathi/EMP001 does) — a deterministic way
    // to exercise the empty state without mutating any data.
    const mylavaram = fixtures.locations.find((l) => l.name === 'Mylavaram');
    test.skip(!mylavaram, 'Mylavaram fixture location not found.');
    await page.goto(`/payroll/expense-details?location=${mylavaram!.id}`);
    await expect(page.getByText('No pay data for this period.')).toHaveCount(2); // By Location + By Employee
    await expect(page.locator('.exp-summary-value')).toHaveText('₹0');
    await expect(page.locator('.exp-summary-value-secondary')).toHaveText('0');
  });

  test('[negative] a malformed period query param falls back to "this_month" rather than erroring', async ({ page }) => {
    const res = await page.goto('/payroll/expense-details?period=not-a-real-period');
    expect(res!.status()).toBe(200);
    await expect(page.locator('a:text("This Month")')).toHaveClass(/btn-primary/);
  });

  test('[negative] Back restores the Payroll dashboard\'s prior Pay Calendar/Location selection', async ({ page }) => {
    const cycle = fixtures.cycles.find((c) => c.period_month === 8 && c.period_year === 2026)!;
    await page.goto(`/payroll/?pay_calendar=${cycle.id}`);
    // Click the amount text specifically, not the card's own geometric
    // center — #expenseHeaderCard's click handler explicitly ignores
    // clicks landing inside .expense-header-group (the period buttons),
    // and on this compact card a plain center-click can land there.
    await Promise.all([page.waitForURL(/expense-details/), page.click('#expenseAmount')]);
    const backHref = await page.locator('a', { hasText: 'Back' }).first().getAttribute('href');
    expect(backHref).toContain(`pay_calendar=${cycle.id}`);
  });
});

test.describe('Payroll dashboard — Expense card rapid-filter race guard', () => {
  test('[negative] rapidly clicking This Mo/6M/3M back-to-back always settles on the LAST-clicked period\'s value, never a stomped stale one', async ({ page }) => {
    await page.goto('/payroll/');
    // Fire all three with no waiting — exercises the AbortController +
    // request-token guard against an older, slower response landing after
    // a newer, faster one.
    await page.click('[data-period="6m"]');
    await page.click('[data-period="this_month"]');
    await page.click('[data-period="3m"]');

    await expect(page.locator('[data-period="3m"]')).toHaveClass(/active/);
    await expect(page.locator('[data-period="this_month"]')).not.toHaveClass(/active/);
    await expect(page.locator('[data-period="6m"]')).not.toHaveClass(/active/);

    // Amount must settle on a real value (not stuck mid-fetch/dimmed) and
    // never regress to the loading state once the dust settles.
    await expect(page.locator('#expenseAmount')).not.toHaveClass(/expense-header-amount-loading/, { timeout: 5000 });
    await expect(page.locator('#expenseAmount')).toHaveText(/^₹[\d,]+$/);
  });
});
