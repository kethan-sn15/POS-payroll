import { test, expect } from '@playwright/test';
import path from 'path';

const WORKER_AUTH = path.join(__dirname, '..', '..', 'playwright', '.auth', 'worker.json');
const MANAGER_AUTH = path.join(__dirname, '..', '..', 'playwright', '.auth', 'manager.json');

test.describe('Payroll — access control', () => {
  test('[negative] unauthenticated request to Payroll home redirects to login', async ({ browser }) => {
    // A truly blank context — no session cookie. Note: browser.newContext()
    // with no arguments still inherits the config's default storageState
    // (admin), so it must be overridden explicitly here to get a genuinely
    // logged-out context.
    const context = await browser.newContext({ storageState: { cookies: [], origins: [] } });
    const page = await context.newPage();
    await page.goto('/payroll/');
    await expect(page).toHaveURL(/\/login/);
    await context.close();
  });

  test('[positive] admin sees the Date/Time Simulator control on Attendance', async ({ page }) => {
    await page.goto('/payroll/attendance');
    await expect(page.locator('#simToggleBtn')).toBeVisible();
  });

  test.describe('as a role with no payroll.view permission (worker)', () => {
    // 'worker' is the DB's default role for a brand-new user and (per
    // security.py's role_permission_codes) has NO payroll.view — the
    // coarse, module-level gate (payroll_access_guard) bounces it to the
    // dashboard before any single Payroll page is ever reached.
    test.use({ storageState: WORKER_AUTH });

    test('[negative] Payroll home is blocked entirely, not just individual features', async ({ page }) => {
      await page.goto('/payroll/');
      // payroll_access_guard redirects to main.dashboard, which for a
      // store-manager-scoped role sends them on to Orders — the exact
      // final landing page isn't the point here, only that Payroll itself
      // was never reached.
      await expect(page).not.toHaveURL(/\/payroll/);
    });

    test('[negative] Attendance is blocked entirely too', async ({ page }) => {
      await page.goto('/payroll/attendance');
      await expect(page).not.toHaveURL(/\/payroll/);
    });
  });

  test.describe('as a payroll-permitted non-admin role (manager)', () => {
    // 'manager' has every permission except users.* (see
    // role_permission_codes) — including payroll.view — so it's the right
    // identity to isolate the Date/Time Simulator's admin-ONLY gate from
    // the coarser page-level permission check above.
    test.use({ storageState: MANAGER_AUTH });

    test('[positive] manager can reach Payroll pages normally', async ({ page }) => {
      await page.goto('/payroll/attendance');
      await expect(page.locator('h1')).toContainText('Log In/Out');
    });

    test('[negative] manager does not see the Date/Time Simulator control', async ({ page }) => {
      await page.goto('/payroll/attendance');
      await expect(page.locator('#simToggleBtn')).toHaveCount(0);
    });

    test('[negative] manager POSTing directly to the Simulator endpoint is rejected (403)', async ({ request }) => {
      // Bypasses the UI entirely — confirms the admin gate is enforced
      // server-side, not just hidden client-side.
      const res = await request.post('/payroll/attendance/datetime-simulator', {
        form: { datetime: '2026-01-01T09:00' },
      });
      expect(res.status()).toBe(403);
    });
  });
});
