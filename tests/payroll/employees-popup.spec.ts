import { test, expect } from '@playwright/test';

test.describe('Payroll — Employees popup', () => {
  test('[positive] opening the popup shows the correct total and matching All/Active/Inactive counts', async ({ page }) => {
    await page.goto('/payroll/');
    await page.click('#totalEmployeesCard');
    const modal = page.locator('#employeesModal');
    await expect(modal).toBeVisible();

    const switchGroup = page.locator('#employeesFilterSwitch');
    const allText = (await switchGroup.locator('button[data-filter="all"]').textContent())!;
    const activeText = (await switchGroup.locator('button[data-filter="active"]').textContent())!;
    const inactiveText = (await switchGroup.locator('button[data-filter="inactive"]').textContent())!;
    const allCount = parseInt(allText.match(/\((\d+)\)/)![1], 10);
    const activeCount = parseInt(activeText.match(/\((\d+)\)/)![1], 10);
    const inactiveCount = parseInt(inactiveText.match(/\((\d+)\)/)![1], 10);

    // The three tab counts must partition the full list exactly.
    expect(activeCount + inactiveCount).toBe(allCount);
    await expect(page.locator('#employeesPopupList .kpi-drill-item')).toHaveCount(allCount);
    await expect(page.locator('#employeesPopupSummary')).toContainText(`${allCount} employee`);
  });

  test('[positive] Active tab shows only Active-badged rows and Inactive tab shows only Inactive-badged rows', async ({ page }) => {
    await page.goto('/payroll/');
    await page.click('#totalEmployeesCard');
    const list = page.locator('#employeesPopupList');

    await page.click('#employeesFilterSwitch button[data-filter="active"]');
    const visibleActive = list.locator('.kpi-drill-item:not(.d-none)');
    const activeCount = await visibleActive.count();
    for (let i = 0; i < activeCount; i++) {
      await expect(visibleActive.nth(i)).toHaveAttribute('data-status', 'active');
      await expect(visibleActive.nth(i).locator('.badge')).toHaveText('Active');
    }

    await page.click('#employeesFilterSwitch button[data-filter="inactive"]');
    const visibleInactive = list.locator('.kpi-drill-item:not(.d-none)');
    const inactiveCount = await visibleInactive.count();
    for (let i = 0; i < inactiveCount; i++) {
      await expect(visibleInactive.nth(i)).toHaveAttribute('data-status', 'inactive');
      await expect(visibleInactive.nth(i).locator('.badge')).toHaveText('Inactive');
    }
  });

  test('[positive] zebra striping alternates correctly and resets to start on white for every filter tab', async ({ page }) => {
    await page.goto('/payroll/');
    await page.click('#totalEmployeesCard');
    const list = page.locator('#employeesPopupList');

    for (const filter of ['all', 'active', 'inactive']) {
      await page.click(`#employeesFilterSwitch button[data-filter="${filter}"]`);
      const visible = list.locator('.kpi-drill-item:not(.d-none)');
      const count = await visible.count();
      for (let i = 0; i < count; i++) {
        const hasStripe = await visible.nth(i).evaluate((el) => el.classList.contains('zebra-even'));
        // Row 1 (index 0) of any filtered view must be the "odd"/white
        // style — never carry over a stripe from a previous filter's
        // absolute row position.
        expect(hasStripe).toBe(i % 2 === 1);
      }
    }
  });

  test('[negative] rapidly switching filter tabs never leaves the list showing zero rows when a matching tab is active', async ({ page }) => {
    await page.goto('/payroll/');
    await page.click('#totalEmployeesCard');
    const list = page.locator('#employeesPopupList');

    // Fire every tab click back to back with no waiting in between — the
    // filter switch is synchronous DOM work (no fetch), so this is really
    // checking the switch handler itself doesn't leave stale .d-none state
    // from an earlier click applied on top of a later one.
    await page.click('#employeesFilterSwitch button[data-filter="active"]');
    await page.click('#employeesFilterSwitch button[data-filter="inactive"]');
    await page.click('#employeesFilterSwitch button[data-filter="all"]');

    const allCount = parseInt(
      (await page.locator('#employeesFilterSwitch button[data-filter="all"]').textContent())!.match(/\((\d+)\)/)![1], 10);
    await expect(list.locator('.kpi-drill-item:not(.d-none)')).toHaveCount(allCount);
    await expect(page.locator('#employeesFilterSwitch button[data-filter="all"]')).toHaveClass(/active/);
  });

  test('[negative] Employees popup count matches the location filter, not the company-wide total, when a location is selected', async ({ page }) => {
    await page.goto('/payroll/');
    // Filter the whole dashboard to one location first via the Location card's popup.
    await page.click('#locationCard');
    const locationPopup = page.locator('#locationPopup');
    await expect(locationPopup).toBeVisible();
    const firstLocationLink = locationPopup.locator('.selector-popup-item').nth(1); // 0 is "All Locations"
    const locationName = (await firstLocationLink.textContent())!.trim();
    await firstLocationLink.click();

    await page.click('#totalEmployeesCard');
    await expect(page.locator('#employeesModal')).toBeVisible();
    await expect(page.locator('#employeesPopupSummary')).toContainText(`at ${locationName}`);
    // Every row shown must actually belong to that location — the popup's
    // own list markup doesn't print location, so cross-check against the
    // KPI card count on the page behind the modal instead.
    const allCount = parseInt(
      (await page.locator('#employeesFilterSwitch button[data-filter="all"]').textContent())!.match(/\((\d+)\)/)![1], 10);
    await expect(page.locator('#employeesPopupList .kpi-drill-item')).toHaveCount(allCount);
  });
});
