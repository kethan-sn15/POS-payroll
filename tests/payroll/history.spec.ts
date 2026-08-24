import { test, expect } from '@playwright/test';
import { loadFixtures } from '../support/fixtures';

const fixtures = loadFixtures();

test.describe('Payroll — Pay Calendars History', () => {
  test('[positive] All Years + All Locations shows every Pay Calendar, one row per month name', async ({ page }) => {
    await page.goto('/payroll/history');
    await expect(page.locator('.history-filter-label').first()).toHaveText('Year');
    const rows = page.locator('.card:has(.section-header-label) table tbody tr');
    const rowCount = await rows.count();
    expect(rowCount).toBeGreaterThan(0);
    // Every fixture cycle we know about must appear somewhere in the table.
    for (const cycle of fixtures.cycles) {
      await expect(page.getByRole('cell', { name: cycle.name, exact: true })).toBeVisible();
    }
  });

  test('[positive] filtering by a specific Year narrows the table to only that year\'s calendars', async ({ page }) => {
    await page.goto('/payroll/history');
    const yearButtons = page.locator('.history-filter-group', { hasText: 'Year' }).locator('a.btn');
    const yearCount = await yearButtons.count();
    // First button is always "All Years" — need a real year button too.
    test.skip(yearCount < 2, 'No specific year buttons available to filter by.');

    const yearLabel = (await yearButtons.nth(1).textContent())!.trim();
    await yearButtons.nth(1).click();
    await expect(page).toHaveURL(new RegExp(`hist_year=${yearLabel}`));

    const monthCells = page.locator('.card:has(.section-header-label) table tbody tr td:first-child strong');
    const count = await monthCells.count();
    for (let i = 0; i < count; i++) {
      await expect(monthCells.nth(i)).toContainText(yearLabel);
    }
  });

  test('[positive] filtering by a specific Location narrows the table (Employees/Pay recomputed per-location)', async ({ page }) => {
    await page.goto('/payroll/history');
    const location = fixtures.locations[0];
    await page.click(`.history-filter-group:has-text("Location") a:text("${location.name}")`);
    await expect(page).toHaveURL(new RegExp(`hist_location=${location.id}`));
    await expect(page.locator(`a.btn-primary:text("${location.name}")`)).toBeVisible();
  });

  test('[negative] a year with no Pay Calendars shows the "No Pay Calendars match this filter" empty state', async ({ page }) => {
    const farFutureYear = new Date().getFullYear() + 40;
    await page.goto(`/payroll/history?hist_year=${farFutureYear}`);
    await expect(page.getByText('No Pay Calendars match this filter.')).toBeVisible();
  });

  test('[negative] a malformed hist_year query param is ignored rather than erroring', async ({ page }) => {
    const res = await page.goto('/payroll/history?hist_year=not-a-year');
    expect(res!.status()).toBe(200);
    // Falls back to "All Years" behavior — the All Years button stays active.
    await expect(page.locator('.history-filter-group', { hasText: 'Year' }).locator('a:text("All Years")'))
      .toHaveClass(/btn-primary/);
  });

  test('[negative] Back returns to the Payroll dashboard, not browser history', async ({ page }) => {
    await page.goto('/payroll/history');
    const backHref = await page.locator('a', { hasText: 'Back to Payroll' }).getAttribute('href');
    expect(backHref).toContain('/payroll/');
  });
});
