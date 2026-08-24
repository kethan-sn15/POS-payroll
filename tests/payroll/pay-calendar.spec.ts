import { test, expect } from '@playwright/test';
import { loadFixtures, cleanupCycle, deleteEntry, setStaffActive } from '../support/fixtures';

const fixtures = loadFixtures();
const augustCycle = fixtures.cycles.find((c) => c.period_month === 8 && c.period_year === 2026)!;
const existingCycle = fixtures.cycles[0]; // any real, already-existing period

test.describe('Payroll — Create Pay Calendar', () => {
  test('[positive] creating a Pay Calendar for a free month succeeds and it becomes selectable', async ({ page }) => {
    await page.goto('/payroll/');
    await page.click('#createCalendarCard');
    const modal = page.locator('#createCalendarModal');
    await expect(modal).toBeVisible();

    const yearLabel = await modal.locator('#calPickerYearLabel').textContent();
    const year = parseInt(yearLabel!.trim(), 10);
    // The grid always opens on next_year — a month the server has already
    // confirmed has no existing calendar — so the first enabled button is
    // always safe to click.
    const enabledBtn = modal.locator('.cal-picker-month-btn:not([disabled])').first();
    const monthName = (await enabledBtn.textContent())!.trim();
    const monthIndex = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August',
      'September', 'October', 'November', 'December'].indexOf(monthName) + 1;

    await Promise.all([page.waitForURL(/pay_calendar=/), enabledBtn.click()]);

    await expect(page.locator('#payCalendarCard .kpi-value-text')).toContainText(`${monthName} ${year}`);

    cleanupCycle(monthIndex, year);
  });

  test('[negative] creating a Pay Calendar for a month that already has one is rejected', async ({ request }) => {
    const res = await request.post('/payroll/payroll-cycles', {
      form: { month: String(existingCycle.period_month), year: String(existingCycle.period_year) },
    });
    expect(res.status()).toBe(400);
    const body = await res.json();
    expect(body.success).toBe(false);
    expect(body.message).toContain(existingCycle.name);
  });

  test('[negative] an out-of-range month value is rejected', async ({ request }) => {
    const res = await request.post('/payroll/payroll-cycles', { form: { month: '13', year: '2026' } });
    expect(res.status()).toBe(400);
    const body = await res.json();
    expect(body.success).toBe(false);
  });

  test('[negative] a non-numeric month/year is rejected', async ({ request }) => {
    const res = await request.post('/payroll/payroll-cycles', { form: { month: 'abc', year: '2026' } });
    expect(res.status()).toBe(400);
  });
});

test.describe('Payroll — Configure / Save a calculation', () => {
  // Every test in this block targets the same cycle+employee row — see the
  // note in datetime-simulator.spec.ts.
  test.describe.configure({ mode: 'serial' });

  const staff = fixtures.staff.find((s) => s.employee_id === 'EMP004')!; // Ramya ch

  test.afterEach(async () => {
    deleteEntry(staff.id, augustCycle.id);
  });

  test('[positive] Configure -> Save persists and the employee moves from Pending to Saved', async ({ page }) => {
    await page.goto(`/payroll/payroll-cycles/${augustCycle.id}`);
    const row = page.locator(`tr:has-text("${staff.employee_id}")`);
    await expect(row.locator('.badge')).toHaveText('Pending');

    await row.getByRole('button', { name: 'Configure' }).click();
    const modal = page.locator('#calculatorModal');
    await expect(modal).toBeVisible();
    await expect(modal.locator('#calc-save-btn')).toBeVisible({ timeout: 10_000 });

    await modal.locator('#calc-save-btn').click();
    await expect(modal.locator('#calc-save-feedback')).toContainText('Saved.', { timeout: 10_000 });

    // The modal closes itself ~900ms after a successful save, and the
    // underlying table refreshes live (no page reload) — see
    // calculate_modal.html / refreshCycleContent().
    await expect(modal).toBeHidden({ timeout: 5_000 });
    const rowAfter = page.locator(`tr:has-text("${staff.employee_id}")`);
    await expect(rowAfter.locator('.badge')).toHaveText('Saved');
  });

  test('[negative] To date before From date is rejected server-side', async ({ request }) => {
    const res = await request.post(
      `/payroll/payroll-cycles/${augustCycle.id}/staff/${staff.id}/calculate`,
      { form: { from_date: '2026-08-31', to_date: '2026-08-01', leave_dates: '[]', deduction_amount: '0' } },
    );
    expect(res.status()).toBe(400);
    const body = await res.json();
    expect(body.success).toBe(false);
    expect(body.message).toContain('To date must be on or after From date');
  });

  test('[negative] a malformed date is rejected server-side', async ({ request }) => {
    const res = await request.post(
      `/payroll/payroll-cycles/${augustCycle.id}/staff/${staff.id}/calculate`,
      { form: { from_date: 'not-a-date', to_date: '2026-08-31', leave_dates: '[]', deduction_amount: '0' } },
    );
    expect(res.status()).toBe(400);
  });

  test('[negative] Configure/Save for a nonexistent employee 404s', async ({ request }) => {
    const res = await request.post(
      `/payroll/payroll-cycles/${augustCycle.id}/staff/00000000-0000-0000-0000-000000000000/calculate`,
      { form: { from_date: '2026-08-01', to_date: '2026-08-31', leave_dates: '[]', deduction_amount: '0' } },
    );
    expect(res.status()).toBe(404);
  });
});

test.describe('Payroll — completed-cycle reopen regression', () => {
  // Regression coverage for the bug where a cycle auto-locked to
  // "completed" permanently hid a currently-eligible active employee who
  // became eligible only AFTER the lock (e.g. reactivated) — see
  // _load_cycle_view_data's gap-detection / auto-reopen.
  const staffA = fixtures.staff.find((s) => s.employee_id === 'EMP004')!; // Ramya
  const staffB = fixtures.staff.find((s) => s.employee_id === 'EMP005')!; // Srinavas

  test.afterEach(async () => {
    deleteEntry(staffA.id, augustCycle.id);
    deleteEntry(staffB.id, augustCycle.id);
    setStaffActive(staffB.id, true); // always restore — see set_staff_active.py's own warning
  });

  test('[regression] a cycle reopens and shows a newly-eligible employee instead of hiding them forever', async ({ page, request }) => {
    // Deactivate every OTHER currently-active staff member at run time so
    // staffA is the only one left in the open-cycle eligible pool, then
    // save staffA alone — that's enough to flip the cycle to 'completed'.
    const others = fixtures.staff.filter((s) => s.id !== staffA.id && s.is_active);
    for (const o of others) setStaffActive(o.id, false);

    try {
      await request.post(`/payroll/payroll-cycles/${augustCycle.id}/staff/${staffA.id}/calculate`, {
        form: { from_date: '2026-08-01', to_date: '2026-08-31', leave_dates: '[]', deduction_amount: '0' },
      });

      await page.goto(`/payroll/payroll-cycles/${augustCycle.id}`);
      await expect(page.locator('.cycle-banner-pill')).toHaveText('Saved');
      await expect(page.getByText(staffB.first_name, { exact: false })).toHaveCount(0);

      // Reactivate staffB — now eligible again, but the cycle is still
      // "completed" from the snapshot taken a moment ago.
      setStaffActive(staffB.id, true);

      await page.reload();
      await expect(page.getByText(`${staffB.first_name} ${staffB.last_name}`)).toBeVisible();
      const row = page.locator(`tr:has-text("${staffB.employee_id}")`);
      await expect(row.locator('.badge')).toHaveText('Pending');
    } finally {
      for (const o of others) setStaffActive(o.id, true);
    }
  });
});
