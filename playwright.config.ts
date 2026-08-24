import { defineConfig, devices } from '@playwright/test';

/**
 * Read environment variables from file.
 * https://github.com/motdotla/dotenv
 */
// import dotenv from 'dotenv';
// import path from 'path';
// dotenv.config({ path: path.resolve(__dirname, '.env') });

/**
 * See https://playwright.dev/docs/test-configuration.
 */
export default defineConfig({
  testDir: './tests',
  /* Mints the admin/worker session cookies and snapshots real staff/
     location/cycle fixtures before any spec runs — see
     tests/support/global-setup.ts. */
  globalSetup: './tests/support/global-setup.ts',
  /* Run tests in files in parallel */
  fullyParallel: true,
  /* Fail the build on CI if you accidentally left test.only in the source code. */
  forbidOnly: !!process.env.CI,
  /* Retry on CI only */
  retries: process.env.CI ? 2 : 0,
  /* This suite exercises a single shared Flask dev server (Werkzeug,
     "do not use in production") against real Postgres rows several specs
     intentionally share (see tests/support/fixtures.ts) — parallel workers
     produced real races (one test's DB write landing mid-assert in
     another) that had nothing to do with the app itself. One worker keeps
     the whole run deterministic; within-file races are also guarded via
     test.describe.configure({ mode: 'serial' }) where a file's own tests
     share a fixture, so this is defense in depth, not the only fix. */
  workers: 1,
  /* Reporter to use. See https://playwright.dev/docs/test-reporters */
  reporter: 'html',
  /* Shared settings for all the projects below. See https://playwright.dev/docs/api/class-testoptions. */
  use: {
    /* Base URL to use in actions like `await page.goto('')`. */
    baseURL: process.env.PW_BASE_URL || 'http://localhost:5000',

    /* Admin by default — most Payroll specs need it; the few
       negative/permission tests that need a non-admin identity override
       this per-file with test.use({ storageState: WORKER_AUTH }). */
    storageState: './playwright/.auth/admin.json',

    /* Collect trace when retrying the failed test. See https://playwright.dev/docs/trace-viewer */
    trace: 'on-first-retry',
  },

  /* Starts the Flask dev server for the test run if one isn't already
     running on PW_BASE_URL (reuseExistingServer) — this project's server
     is normally started manually (see README), so tests reuse that by
     default rather than fighting over the port. */
  webServer: {
    command: 'python app.py',
    cwd: './pos',
    url: process.env.PW_BASE_URL || 'http://localhost:5000',
    reuseExistingServer: !process.env.CI,
    timeout: 60_000,
  },

  /* Configure projects for major browsers */
  projects: [
    {
      name: 'chromium',
      use: { ...devices['Desktop Chrome'] },
    },

    {
      name: 'firefox',
      use: { ...devices['Desktop Firefox'] },
    },

    {
      name: 'webkit',
      use: { ...devices['Desktop Safari'] },
    },

    /* Test against mobile viewports. */
    // {
    //   name: 'Mobile Chrome',
    //   use: { ...devices['Pixel 5'] },
    // },
    // {
    //   name: 'Mobile Safari',
    //   use: { ...devices['iPhone 12'] },
    // },

    /* Test against branded browsers. */
    // {
    //   name: 'Microsoft Edge',
    //   use: { ...devices['Desktop Edge'], channel: 'msedge' },
    // },
    // {
    //   name: 'Google Chrome',
    //   use: { ...devices['Desktop Chrome'], channel: 'chrome' },
    // },
  ],
});
