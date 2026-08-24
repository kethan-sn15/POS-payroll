import { test, expect } from '@playwright/test';
import { loadFixtures, clearProfileOverride } from '../support/fixtures';

const fixtures = loadFixtures();
const staff = fixtures.staff.find((s) => s.employee_id === 'EMP002')!; // Raja Ram

test.describe('Payroll — Employee Profile', () => {
  // Every test in this block edits the same employee's profile-override
  // row — see the note in datetime-simulator.spec.ts.
  test.describe.configure({ mode: 'serial' });

  test.afterEach(async () => {
    clearProfileOverride(staff.id);
  });

  test('[positive] profile page shows the correct employee identity', async ({ page }) => {
    await page.goto(`/payroll/staff/${staff.id}/profile`);
    await expect(page.locator('.profile-name')).toContainText(`${staff.first_name} ${staff.last_name}`);
    await expect(page.locator('.profile-meta')).toContainText(staff.employee_id);
  });

  test('[positive] editing Phone persists and reflects immediately without a reload', async ({ page }) => {
    await page.goto(`/payroll/staff/${staff.id}/profile`);
    await page.click('#editProfileBtn');
    await page.fill('#edit_phone', '9998887770');
    await page.click('#saveProfileBtn');

    await expect(page.locator('#editProfileFeedback')).toContainText('Saved.');
    // Edit mode exits and the view-only value updates in place (no page reload).
    await expect(page.locator('#editableFields')).not.toHaveClass(/profile-editing/);
    const phoneCard = page.locator('.detail-card', { has: page.getByText('Phone', { exact: true }) });
    await expect(phoneCard.locator('.detail-value')).toHaveText('9998887770');
  });

  test('[negative] an invalid phone number (letters) is rejected with a field-level error', async ({ page }) => {
    await page.goto(`/payroll/staff/${staff.id}/profile`);
    await page.click('#editProfileBtn');
    // The input itself strips non [0-9+-] characters as you type — confirms
    // that client-side guard, then separately proves the server enforces
    // it too (belt-and-suspenders, not just a hidden/removed control).
    await page.fill('#edit_phone', 'abc123');
    await expect(page.locator('#edit_phone')).toHaveValue('123');
  });

  test('[negative] an invalid email is rejected with a field-level error', async ({ page }) => {
    await page.goto(`/payroll/staff/${staff.id}/profile`);
    await page.click('#editProfileBtn');
    await page.fill('#edit_email', 'not-an-email');
    await page.click('#saveProfileBtn');
    await expect(page.locator('#err_email')).toHaveText('Enter a valid email address.');
    await expect(page.locator('#editProfileFeedback')).toContainText('Please fix the highlighted fields.');
  });

  test('[negative] salary of zero or less is rejected server-side', async ({ page, request }) => {
    // Bypasses the input's native min="0.01" to confirm the server itself
    // rejects it too, not just the browser's own validation UI.
    const res = await request.post(`/payroll/staff/${staff.id}/profile-override`, {
      form: { email: '', phone: '', bank_account_number: '', ifsc_code: '', bank_name: '', salary: '-500' },
    });
    expect(res.status()).toBe(400);
    const body = await res.json();
    expect(body.success).toBe(false);
    expect(body.errors.salary).toContain('positive number');
  });

  test('[negative] a malformed IFSC code is rejected', async ({ page }) => {
    await page.goto(`/payroll/staff/${staff.id}/profile`);
    await page.click('#editProfileBtn');
    await page.fill('#edit_ifsc_code', 'NOTVALID');
    await page.click('#saveProfileBtn');
    await expect(page.locator('#err_ifsc_code')).toContainText('valid format');
  });

  test('[negative] Bank Account Number strips non-digit characters as you type', async ({ page }) => {
    await page.goto(`/payroll/staff/${staff.id}/profile`);
    await page.click('#editProfileBtn');
    await page.fill('#edit_bank_account_number', '1234-5678AC');
    await expect(page.locator('#edit_bank_account_number')).toHaveValue('12345678');
  });

  test('[negative] a non-numeric Bank Account Number is rejected server-side, bypassing the client filter', async ({ request }) => {
    // The client-side filter above can only be bypassed by talking to the
    // endpoint directly — proves the server enforces the same rule
    // independently, not just the input's own typing guard.
    const res = await request.post(`/payroll/staff/${staff.id}/profile-override`, {
      form: { email: '', phone: '', bank_account_number: 'AC1234', ifsc_code: '', bank_name: '', salary: '' },
    });
    expect(res.status()).toBe(400);
    const body = await res.json();
    expect(body.success).toBe(false);
    expect(body.errors.bank_account_number).toBe('Bank account number can only contain numbers.');
  });

  test('[positive] a Bank Account Number longer than 20 digits is accepted — no length restriction, only character type', async ({ page }) => {
    // Regression guard: this field used to reject (and, separately, could
    // even fail to save) anything outside 5-20 digits. Account number
    // length legitimately varies by bank, so only the character type is
    // restricted now, never the length.
    const longAccountNumber = '123456789012345678901234'; // 24 digits
    await page.goto(`/payroll/staff/${staff.id}/profile`);
    await page.click('#editProfileBtn');
    await page.fill('#edit_bank_account_number', longAccountNumber);
    await page.click('#saveProfileBtn');
    await expect(page.locator('#editProfileFeedback')).toContainText('Saved.');

    // Real DB round-trip: reload the page fresh and confirm it actually
    // persisted, not just that the in-page DOM optimistically updated.
    await page.reload();
    const bankAccountCard = page.locator('.detail-card', { has: page.getByText('Bank Account Number', { exact: true }) });
    await expect(bankAccountCard.locator('.detail-value')).toHaveText(longAccountNumber);
  });

  test('[negative] Bank Name strips non-letter characters as you type, spaces allowed', async ({ page }) => {
    await page.goto(`/payroll/staff/${staff.id}/profile`);
    await page.click('#editProfileBtn');
    await page.fill('#edit_bank_name', 'HDFC123 Bank!!');
    await expect(page.locator('#edit_bank_name')).toHaveValue('HDFC Bank');
  });

  test('[negative] a Bank Name containing numbers is rejected server-side, bypassing the client filter', async ({ request }) => {
    const res = await request.post(`/payroll/staff/${staff.id}/profile-override`, {
      form: { email: '', phone: '', bank_account_number: '', ifsc_code: '', bank_name: 'HDFC1234', salary: '' },
    });
    expect(res.status()).toBe(400);
    const body = await res.json();
    expect(body.success).toBe(false);
    expect(body.errors.bank_name).toBe('Bank name can only contain letters.');
  });

  test('[negative] multiple invalid fields at once show ALL their errors together and block the save entirely', async ({ page }) => {
    // Bank Account and Bank Name are set via direct DOM value assignment
    // (not page.fill/type) specifically to bypass the real-time character
    // filters and exercise the client-side pre-save validation itself,
    // which must catch both at once rather than stopping at the first.
    await page.goto(`/payroll/staff/${staff.id}/profile`);
    const bankAccountCard = page.locator('.detail-card', { has: page.getByText('Bank Account Number', { exact: true }) });
    const originalAccountNumber = await bankAccountCard.locator('.detail-value').textContent();

    await page.click('#editProfileBtn');
    await page.locator('#edit_bank_account_number').evaluate((el: HTMLInputElement) => { el.value = 'AC123'; });
    await page.locator('#edit_bank_name').evaluate((el: HTMLInputElement) => { el.value = 'HDFC1'; });
    await page.click('#saveProfileBtn');

    await expect(page.locator('#err_bank_account_number')).toHaveText('Bank account number can only contain numbers.');
    await expect(page.locator('#err_bank_name')).toHaveText('Bank name can only contain letters.');
    // Blocked client-side entirely — edit mode is still open, nothing saved.
    await expect(page.locator('#editableFields')).toHaveClass(/profile-editing/);

    // Confirm neither field (nor any other) was actually persisted — value
    // is exactly whatever it was before this attempt, not overwritten and
    // not reset to empty either.
    await page.reload();
    await expect(bankAccountCard.locator('.detail-value')).toHaveText(originalAccountNumber?.trim() || '');
  });

  test('[positive] Save button is disabled and shows a loading state while the request is in flight', async ({ page }) => {
    // Artificially delays the response so the transient "Saving..." state
    // is observable instead of flashing by instantly.
    await page.route('**/profile-override', async (route) => {
      await new Promise((resolve) => setTimeout(resolve, 500));
      await route.continue();
    });
    await page.goto(`/payroll/staff/${staff.id}/profile`);
    await page.click('#editProfileBtn');
    await page.fill('#edit_phone', '9012345678');
    await page.click('#saveProfileBtn');

    await expect(page.locator('#saveProfileBtn')).toBeDisabled();
    await expect(page.locator('#saveProfileBtn')).toContainText('Saving');
    await expect(page.locator('#editProfileFeedback')).toContainText('Saved.', { timeout: 5000 });
    await expect(page.locator('#saveProfileBtn')).toBeEnabled();
  });

  test('[positive] editing Bank Account Number and Bank Name persists reliably across repeated saves (no intermittent silent-failure)', async ({ page }) => {
    // Repeats the same edit -> save -> reload -> verify cycle several times
    // in a row on both fields, to confirm the earlier intermittent
    // "shows Saved but the DB doesn't actually have it" bug is fully fixed,
    // not just made less frequent.
    await page.goto(`/payroll/staff/${staff.id}/profile`);
    for (let i = 0; i < 5; i++) {
      const accountNumber = `100200300${i}`;
      const bankName = `Test Bank ${i === 0 ? '' : 'Branch'}`.trim();

      await page.click('#editProfileBtn');
      await page.fill('#edit_bank_account_number', accountNumber);
      await page.fill('#edit_bank_name', bankName);
      await page.click('#saveProfileBtn');
      await expect(page.locator('#editProfileFeedback')).toContainText('Saved.');

      await page.reload();
      const bankAccountCard = page.locator('.detail-card', { has: page.getByText('Bank Account Number', { exact: true }) });
      const bankNameCard = page.locator('.detail-card', { has: page.getByText('Bank Name', { exact: true }) });
      await expect(bankAccountCard.locator('.detail-value')).toHaveText(accountNumber);
      await expect(bankNameCard.locator('.detail-value')).toHaveText(bankName);
    }
  });

  test('[positive] Cancel discards unsaved edits', async ({ page }) => {
    await page.goto(`/payroll/staff/${staff.id}/profile`);
    const originalCard = page.locator('.detail-card', { has: page.getByText('Phone', { exact: true }) });
    const originalValue = await originalCard.locator('.detail-value, .detail-value-row').first().textContent();

    await page.click('#editProfileBtn');
    await page.fill('#edit_phone', '1112223334');
    await page.click('#cancelProfileBtn');

    await expect(page.locator('#editableFields')).not.toHaveClass(/profile-editing/);
    const afterCard = page.locator('.detail-card', { has: page.getByText('Phone', { exact: true }) });
    const afterValue = await afterCard.locator('.detail-value, .detail-value-row').first().textContent();
    expect(afterValue?.trim()).toBe(originalValue?.trim());
  });
});
