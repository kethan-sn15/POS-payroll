import { test, expect } from '@playwright/test';
import { loadFixtures } from '../support/fixtures';

const fixtures = loadFixtures();
const cycle = fixtures.cycles.find((c) => c.period_month === 8 && c.period_year === 2026)!;
const location = fixtures.locations[0];

test.describe('Payroll — Back navigation', () => {
  test('[positive] Home (Month + Location selected) -> Attendance -> Back restores the exact prior state', async ({ page }) => {
    await page.goto(`/payroll/?pay_calendar=${cycle.id}&location=${location.id}`);
    const homeUrl = page.url();
    await expect(page.locator('#payCalendarCard .kpi-value-text')).toContainText(cycle.name);

    await page.click('#clockInOutCard');
    await expect(page).toHaveURL(/\/payroll\/attendance/);

    const backLink = page.locator('a', { hasText: 'Back' }).first();
    await backLink.click();

    expect(page.url()).toBe(homeUrl);
    await expect(page.locator('#payCalendarCard .kpi-value-text')).toContainText(cycle.name);
    const currentLocationText = await page.locator('#locationCard .kpi-value-text').textContent();
    expect(currentLocationText).toContain(location.name);
  });

  test('[positive] Cycle Detail -> Employee Profile -> Back returns to that same Cycle Detail page', async ({ page }) => {
    await page.goto(`/payroll/payroll-cycles/${cycle.id}`);
    const cycleUrl = page.url();

    const viewLink = page.locator('a', { hasText: 'View' }).first();
    await viewLink.click();
    await expect(page).toHaveURL(/\/staff\/.+\/profile/);

    await page.locator('a', { hasText: 'Back' }).first().click();
    expect(page.url()).toBe(cycleUrl);
  });

  test('[negative] Back is a real link, not an in-page reversal — the URL genuinely changes', async ({ page }) => {
    await page.goto('/payroll/attendance');
    const attendanceUrl = page.url();
    const backHref = await page.locator('a', { hasText: 'Back' }).first().getAttribute('href');
    expect(backHref).toBeTruthy();
    expect(new URL(backHref!, attendanceUrl).pathname).not.toBe(new URL(attendanceUrl).pathname);

    await page.locator('a', { hasText: 'Back' }).first().click();
    expect(page.url()).not.toBe(attendanceUrl);
  });
});
