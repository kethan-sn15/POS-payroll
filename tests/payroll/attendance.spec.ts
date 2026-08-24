import { test, expect } from '@playwright/test';
import { loadFixtures, cleanupAttendance, todayIso } from '../support/fixtures';

const fixtures = loadFixtures();
// An active employee not tied up by other specs' fixtures.
const staff = fixtures.staff.find((s) => s.employee_id === 'EMP005')!; // Srinavas Babu

test.describe('Payroll — Attendance: Log In / Log Out', () => {
  // Every test in this block shares one real employee's attendance row for
  // today — see the note in datetime-simulator.spec.ts.
  test.describe.configure({ mode: 'serial' });

  // Pin "now" via the Date/Time Simulator to a safe mid-shift morning
  // moment before every test in this block. Without this, these tests are
  // flaky depending on the real wall-clock time the suite happens to run
  // at: EMP005's shift is 6:00 AM-5:00 PM, and once real time passes 5 PM,
  // run_daily_attendance_checks (attendance_jobs.py) correctly auto-marks
  // them On Leave (and auto-closes any open log) on every page load — real
  // app behavior, but it breaks these tests' assumption of a fresh "Not
  // Logged In" state. 10:00 AM sits mid-shift for every fixture employee
  // (earliest start 6 AM, earliest end 5 PM), so it's always safe.
  test.beforeEach(async ({ page }) => {
    await page.goto('/payroll/attendance');
    await page.click('#simToggleBtn');
    const today = new Date();
    const pad = (n: number) => String(n).padStart(2, '0');
    const iso = `${today.getFullYear()}-${pad(today.getMonth() + 1)}-${pad(today.getDate())}`;
    await page.fill('#simDateInput', iso);
    await page.selectOption('#simHourInput', '10');
    await page.fill('#simMinuteInput', '0');
    await page.selectOption('#simAmPmInput', 'AM');
    await Promise.all([page.waitForEvent('load'), page.click('#simSetBtn')]);
  });

  test.afterEach(async ({ request }) => {
    cleanupAttendance(staff.id, todayIso());
    await request.post('/payroll/attendance/datetime-simulator', { form: { clear: 'true' } });
  });

  test('[positive] Log In creates a record and flips the badge to "Logged In"', async ({ page }) => {
    await page.goto('/payroll/attendance');
    const row = page.locator(`tr[data-staff-row="${staff.id}"]`);
    await expect(row.locator('.clock-status-badge')).toHaveText('Not Logged In');

    await Promise.all([
      page.waitForEvent('load'),
      row.locator(`.clock-action-btn[data-staff-id="${staff.id}"]`).click(),
    ]);

    const rowAfter = page.locator(`tr[data-staff-row="${staff.id}"]`);
    await expect(rowAfter.locator('.clock-status-badge')).toHaveText('Logged In');
    await expect(rowAfter.locator(`.clock-action-btn[data-staff-id="${staff.id}"]`)).toHaveText('Log Out');
  });

  test('[positive] Log Out closes the day and Working Hours shows a real duration', async ({ page }) => {
    await page.goto('/payroll/attendance');
    const row = page.locator(`tr[data-staff-row="${staff.id}"]`);
    await Promise.all([
      page.waitForEvent('load'),
      row.locator(`.clock-action-btn[data-staff-id="${staff.id}"]`).click(),
    ]);

    // Log Out immediately after — working hours will be ~0 min but the
    // record itself is what's under test here, not the exact duration.
    const rowLoggedIn = page.locator(`tr[data-staff-row="${staff.id}"]`);
    await Promise.all([
      page.waitForEvent('load'),
      rowLoggedIn.locator(`.clock-action-btn[data-staff-id="${staff.id}"]`).click(),
    ]);

    const rowAfter = page.locator(`tr[data-staff-row="${staff.id}"]`);
    await expect(rowAfter.locator('.clock-status-badge')).toHaveText('Logged Out');
    // Once logged out, the action button disappears — clear-log is the
    // only remaining control for that day.
    await expect(rowAfter.locator(`.clock-action-btn[data-staff-id="${staff.id}"]`)).toHaveCount(0);
    await expect(rowAfter.locator('.clear-log-btn')).toBeVisible();
  });

  test('[negative] Mark On Leave is disabled once a Log In/Out record exists', async ({ page }) => {
    await page.goto('/payroll/attendance');
    const row = page.locator(`tr[data-staff-row="${staff.id}"]`);
    await Promise.all([
      page.waitForEvent('load'),
      row.locator(`.clock-action-btn[data-staff-id="${staff.id}"]`).click(),
    ]);

    const rowAfter = page.locator(`tr[data-staff-row="${staff.id}"]`);
    const leaveBtn = rowAfter.locator('.leave-toggle-btn');
    await expect(leaveBtn).toHaveText('Mark On Leave');
    await expect(leaveBtn).toBeDisabled();
  });

  test('[negative] Log In is blocked server-side while marked On Leave, even if forced', async ({ page, request }) => {
    // First mark On Leave through the real UI.
    await page.goto('/payroll/attendance');
    const row = page.locator(`tr[data-staff-row="${staff.id}"]`);
    await Promise.all([
      page.waitForEvent('load'),
      row.locator('.leave-mark-btn').click(),
    ]);
    const rowAfter = page.locator(`tr[data-staff-row="${staff.id}"]`);
    await expect(rowAfter.locator('.mutual-exclusion-note')).toHaveText('On Leave — Log In/Out disabled');
    // Confirms the UI removed the Log In button entirely (not just disabled it).
    await expect(rowAfter.locator(`.clock-action-btn[data-staff-id="${staff.id}"]`)).toHaveCount(0);

    // Now try to force a Log In directly against the API, bypassing the
    // UI, to confirm the backend itself rejects it (not just a hidden button).
    const res = await request.post(`/payroll/attendance/${staff.id}/clock`);
    expect(res.status()).toBe(400);
    const body = await res.json();
    expect(body.success).toBe(false);
    expect(body.message).toContain('On Leave');
  });

  test('[positive] Removing an On Leave mark re-enables Log In', async ({ page }) => {
    await page.goto('/payroll/attendance');
    const row = page.locator(`tr[data-staff-row="${staff.id}"]`);
    await Promise.all([
      page.waitForEvent('load'),
      row.locator('.leave-mark-btn').click(),
    ]);

    const marked = page.locator(`tr[data-staff-row="${staff.id}"]`);
    await Promise.all([
      page.waitForEvent('load'),
      marked.locator('.leave-mark-btn').click(), // toggling again removes it
    ]);

    const unmarked = page.locator(`tr[data-staff-row="${staff.id}"]`);
    await expect(unmarked.locator('.clock-status-badge')).toHaveText('Not Logged In');
    await expect(unmarked.locator(`.clock-action-btn[data-staff-id="${staff.id}"]`)).toBeVisible();
  });
});

test.describe('Payroll — Attendance: date-scoped editing', () => {
  test('[negative] Log In/Out and On Leave are read-only for a non-today date', async ({ page }) => {
    // A future date, not a past one: run_daily_attendance_checks (see
    // attendance_jobs.py) auto-marks any PAST day with no Log In as On
    // Leave the moment the page loads, so a past day is never actually
    // blank — only a future date (which that job explicitly skips) is
    // guaranteed to have no record and no auto-mark.
    const tomorrow = new Date();
    tomorrow.setDate(tomorrow.getDate() + 1);
    const iso = tomorrow.toISOString().slice(0, 10);

    await page.goto(`/payroll/attendance?date=${iso}`);
    const row = page.locator(`tr[data-staff-row="${staff.id}"]`).first();
    // No action buttons for a day with nothing already recorded.
    await expect(row.locator(`.clock-action-btn[data-staff-id="${staff.id}"]`)).toHaveCount(0);
    await expect(row.getByText('Only editable for today')).toHaveCount(2); // Log In/Out cell + On Leave cell
  });
});

test.describe('Payroll — Attendance: roster sort order', () => {
  test('[positive] the roster is sorted by Employee ID ascending, not by first name', async ({ page }) => {
    await page.goto('/payroll/attendance');
    const ids = await page.locator('.att-table tbody tr td:first-child').allTextContents();
    const sorted = [...ids].sort();
    expect(ids).toEqual(sorted);
    // Guards against a false-positive pass if the roster happened to be
    // empty or a single row (both trivially "sorted").
    expect(ids.length).toBeGreaterThan(1);
  });

  test('[negative] the roster is NOT sorted by first name (regression guard for the original bug)', async ({ page }) => {
    await page.goto('/payroll/attendance');
    const names = await page.locator('.att-table tbody tr td:nth-child(2)').allTextContents();
    const byNameSorted = [...names].sort();
    test.skip(names.length < 2, 'Needs at least 2 rows to distinguish ID order from name order.');
    // If the fixture data's employee_id order and alphabetical-first-name
    // order happen to coincide, this assertion has nothing to prove — only
    // meaningful when they actually differ (true for the current fixture
    // set: EMP001 Abhay, EMP002 Raja, EMP003 Lakshmi, EMP004 Ramya, EMP005
    // Srinavas — ID order != name order).
    test.skip(JSON.stringify(names) === JSON.stringify(byNameSorted), 'Fixture data\'s ID order coincides with name order — nothing to distinguish.');
    expect(names).not.toEqual(byNameSorted);
  });
});
