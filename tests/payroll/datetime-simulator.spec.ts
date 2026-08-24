import { test, expect } from '@playwright/test';
import { loadFixtures, cleanupAttendance } from '../support/fixtures';

const fixtures = loadFixtures();
// Abhay Singh — 6:00 AM-8:00 PM shift, matches the exact scenario the
// auto-On-Leave timing bug was originally reported and fixed against.
const staff = fixtures.staff.find((s) => s.employee_id === 'EMP001')!;

function isoLocal(d: Date): string {
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

test.describe('Payroll — Date/Time Simulator', () => {
  // These tests share one real employee's attendance_records/
  // attendance_leave_marks row for today's date — running them in
  // parallel would race (e.g. one test's auto-mark appearing mid-assert
  // in another). Serial execution matches how an admin would actually
  // exercise the Simulator anyway: one scenario at a time.
  test.describe.configure({ mode: 'serial' });

  test.afterEach(async () => {
    // Best-effort: clear any active simulation and drop any marks/records
    // this test created for `staff` on today's real date.
    cleanupAttendance(staff.id, isoLocal(new Date()));
  });

  test('[positive] admin can set the simulator and the banner reflects it', async ({ page, request }) => {
    await page.goto('/payroll/attendance');
    await page.click('#simToggleBtn');
    const today = new Date();
    await page.fill('#simDateInput', isoLocal(today));
    await page.selectOption('#simHourInput', '9');
    await page.fill('#simMinuteInput', '30');
    await page.selectOption('#simAmPmInput', 'AM');
    await Promise.all([page.waitForEvent('load'), page.click('#simSetBtn')]);

    await expect(page.locator('.datetime-sim-banner')).toBeVisible();
    await expect(page.locator('.datetime-sim-banner')).toContainText('9:30 AM');

    const status = await (await request.get('/payroll/attendance')).text();
    expect(status).toContain('datetime-sim-banner');
  });

  test('[positive] Clear removes the simulation and restores real time', async ({ page }) => {
    await page.goto('/payroll/attendance');
    await page.click('#simToggleBtn');
    await page.fill('#simDateInput', isoLocal(new Date()));
    await page.selectOption('#simHourInput', '9');
    await page.fill('#simMinuteInput', '0');
    await page.selectOption('#simAmPmInput', 'AM');
    await Promise.all([page.waitForEvent('load'), page.click('#simSetBtn')]);
    await expect(page.locator('.datetime-sim-banner')).toBeVisible();

    await Promise.all([page.waitForEvent('load'), page.click('#simResetBtn')]);
    await expect(page.locator('.datetime-sim-banner')).toHaveCount(0);
  });

  test('[negative] simulating a moment BEFORE shift end does NOT auto-mark On Leave', async ({ page }) => {
    const today = new Date();
    await page.goto('/payroll/attendance');
    await page.click('#simToggleBtn');
    await page.fill('#simDateInput', isoLocal(today));
    await page.selectOption('#simHourInput', '7'); // 7:00 AM — mid-shift (shift is 6 AM-8 PM)
    await page.fill('#simMinuteInput', '0');
    await page.selectOption('#simAmPmInput', 'AM');
    await Promise.all([page.waitForEvent('load'), page.click('#simSetBtn')]);

    const row = page.locator(`tr[data-staff-row="${staff.id}"]`);
    await expect(row.locator('.clock-status-badge')).toHaveText('Not Logged In');
    await expect(row.locator('.mutual-exclusion-note')).toHaveCount(0);

    await page.click('#simToggleBtn');
    await Promise.all([page.waitForEvent('load'), page.click('#simClearBtn')]);
  });

  test('[positive] simulating a moment AFTER shift end DOES auto-mark On Leave (with an Auto flag)', async ({ page }) => {
    const today = new Date();
    await page.goto('/payroll/attendance');
    await page.click('#simToggleBtn');
    await page.fill('#simDateInput', isoLocal(today));
    await page.selectOption('#simHourInput', '9'); // 9:00 PM — after the 8 PM shift end
    await page.fill('#simMinuteInput', '0');
    await page.selectOption('#simAmPmInput', 'PM');
    await Promise.all([page.waitForEvent('load'), page.click('#simSetBtn')]);

    const row = page.locator(`tr[data-staff-row="${staff.id}"]`);
    await expect(row.locator('.mutual-exclusion-note')).toHaveText('On Leave — Log In/Out disabled');

    await page.click('#simToggleBtn');
    await Promise.all([page.waitForEvent('load'), page.click('#simClearBtn')]);
  });

  test('[regression] moving the simulator back to BEFORE shift end retracts a premature auto-mark', async ({ page }) => {
    // Regression coverage for the bug where an auto-On-Leave mark created
    // under one simulated "now" stayed marked forever, even after moving
    // the simulator back to a time before shift end — see
    // attendance_jobs.run_daily_attendance_checks's mid-shift retraction.
    const today = new Date();

    await page.goto('/payroll/attendance');
    await page.click('#simToggleBtn');
    await page.fill('#simDateInput', isoLocal(today));
    await page.selectOption('#simHourInput', '9');
    await page.fill('#simMinuteInput', '0');
    await page.selectOption('#simAmPmInput', 'PM'); // 9:00 PM — past shift end, creates the auto-mark
    await Promise.all([page.waitForEvent('load'), page.click('#simSetBtn')]);

    let row = page.locator(`tr[data-staff-row="${staff.id}"]`);
    await expect(row.locator('.mutual-exclusion-note')).toBeVisible();

    // Move back to 6:14 AM — the exact scenario originally reported.
    await page.click('#simToggleBtn');
    await page.fill('#simDateInput', isoLocal(today));
    await page.selectOption('#simHourInput', '6');
    await page.fill('#simMinuteInput', '14');
    await page.selectOption('#simAmPmInput', 'AM');
    await Promise.all([page.waitForEvent('load'), page.click('#simSetBtn')]);

    row = page.locator(`tr[data-staff-row="${staff.id}"]`);
    await expect(row.locator('.clock-status-badge')).toHaveText('Not Logged In');
    await expect(row.locator(`.clock-action-btn[data-staff-id="${staff.id}"]`)).toBeVisible();

    await page.click('#simToggleBtn');
    await Promise.all([page.waitForEvent('load'), page.click('#simClearBtn')]);
  });
});
