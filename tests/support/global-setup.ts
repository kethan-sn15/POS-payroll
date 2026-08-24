import { execFileSync } from 'child_process';
import fs from 'fs';
import path from 'path';
import type { FullConfig } from '@playwright/test';

/**
 * Authenticates two Playwright storage states — admin and worker (a
 * non-admin role, the DB default for a brand-new user) — by minting a
 * signed Flask session cookie directly (mint_session.py), the same
 * technique this project's own manual verification scripts have used
 * throughout development. This sidesteps the real login flow (magic
 * link/OTP over email), which isn't something a test runner can drive.
 *
 * Also dumps a read-only snapshot of real staff/location/cycle rows
 * (dump_fixtures.py) to fixtures.json so specs have stable IDs to target
 * without hardcoding UUIDs or re-scraping the DOM in every single test.
 */

const AUTH_DIR = path.join(__dirname, '..', '..', 'playwright', '.auth');
const FIXTURES_PATH = path.join(__dirname, 'fixtures.json');

function pythonBin(): string {
  return process.env.PYTHON_BIN || 'python';
}

function mintCookie(email: string, activeLocationId?: string): { name: string; value: string } {
  const scriptPath = path.join(__dirname, 'mint_session.py');
  const args = activeLocationId ? [scriptPath, email, activeLocationId] : [scriptPath, email];
  const out = execFileSync(pythonBin(), args, { encoding: 'utf-8' });
  return JSON.parse(out.trim());
}

function writeStorageState(filename: string, email: string, baseURL: string, activeLocationId?: string) {
  const cookie = mintCookie(email, activeLocationId);
  const url = new URL(baseURL);
  const state = {
    cookies: [
      {
        name: cookie.name,
        value: cookie.value,
        domain: url.hostname,
        path: '/',
        expires: -1,
        httpOnly: true,
        secure: false,
        sameSite: 'Lax' as const,
      },
    ],
    origins: [],
  };
  fs.mkdirSync(AUTH_DIR, { recursive: true });
  fs.writeFileSync(path.join(AUTH_DIR, filename), JSON.stringify(state, null, 2));
}

export default async function globalSetup(config: FullConfig) {
  const baseURL = config.projects[0]?.use?.baseURL || process.env.PW_BASE_URL || 'http://localhost:5000';

  // Snapshot real fixtures first — the worker cookie below needs a real
  // location id to avoid the app's own _require_store_selection redirect.
  const scriptPath = path.join(__dirname, 'dump_fixtures.py');
  const out = execFileSync(pythonBin(), [scriptPath], { encoding: 'utf-8' });
  fs.writeFileSync(FIXTURES_PATH, out.trim());
  const fixtures = JSON.parse(out.trim());
  const firstLocationId: string | undefined = fixtures.locations?.[0]?.id;

  // Admin — full access, including the admin-only Date/Time Simulator.
  writeStorageState('admin.json', 'kethan@sn15.ai', baseURL);

  // Worker — a brand-new email with no admin_emails() override gets the
  // DB's default role ('worker'), giving negative/permission tests a real
  // non-admin identity without ever touching Users & Access' own code.
  // active_location_id is pre-set so tests land on Payroll pages directly
  // instead of the store-selection redirect a truly fresh worker would hit.
  // Note: 'worker' has NO payroll.view permission by default (see
  // security.py's role_permission_codes) — payroll_access_guard bounces it
  // to the dashboard entirely, before any per-feature gate is even reached.
  writeStorageState('worker.json', 'playwright-worker-test@example.test', baseURL, firstLocationId);

  // Manager — payroll-permitted (every permission except users.*) but NOT
  // admin, so it's the right identity for testing an admin-ONLY gate (the
  // Date/Time Simulator) in isolation from the coarser payroll.view check.
  execFileSync(pythonBin(), [path.join(__dirname, 'ensure_manager_user.py'), 'playwright-manager-test@example.test']);
  writeStorageState('manager.json', 'playwright-manager-test@example.test', baseURL, firstLocationId);
}
