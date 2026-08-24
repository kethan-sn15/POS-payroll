import fs from 'fs';
import path from 'path';
import { execFileSync } from 'child_process';

export interface StaffFixture {
  id: string;
  employee_id: string;
  first_name: string;
  last_name: string;
  location_id: string;
  is_active: boolean;
  hire_date: string;
  work_start_time: string;
  work_end_time: string;
}

export interface LocationFixture {
  id: string;
  name: string;
}

export interface CycleFixture {
  id: string;
  name: string;
  status: string;
  period_month: number;
  period_year: number;
  start_date: string;
  end_date: string;
}

export interface FixtureData {
  staff: StaffFixture[];
  locations: LocationFixture[];
  cycles: CycleFixture[];
}

const FIXTURES_PATH = path.join(__dirname, 'fixtures.json');

/** Real staff/location/cycle rows snapshotted by global-setup at the start
 * of the run (see global-setup.ts) — read-only, stable IDs for specs to
 * target instead of hardcoding UUIDs. */
export function loadFixtures(): FixtureData {
  return JSON.parse(fs.readFileSync(FIXTURES_PATH, 'utf-8'));
}

function pythonBin(): string {
  return process.env.PYTHON_BIN || 'python';
}

/** Deletes a Pay Calendar (and its entries) created by a test, by
 * month+year — see tests/support/cleanup_cycle.py. */
export function cleanupCycle(month: number, year: number) {
  execFileSync(pythonBin(), [path.join(__dirname, 'cleanup_cycle.py'), String(month), String(year)]);
}

/** Deletes one staff member's attendance_records/attendance_leave_marks
 * for one date — see tests/support/cleanup_attendance.py. */
export function cleanupAttendance(staffId: string, isoDate: string) {
  execFileSync(pythonBin(), [path.join(__dirname, 'cleanup_attendance.py'), staffId, isoDate]);
}

/** Today's date in the app's local sense (server and test runner are
 * assumed to share a clock — both run on the same machine in dev/CI). */
export function todayIso(): string {
  return new Date().toISOString().slice(0, 10);
}

/** Deletes one staff member's payroll_entries row for one cycle — see
 * tests/support/delete_entry.py. */
export function deleteEntry(staffId: string, cycleId: string) {
  execFileSync(pythonBin(), [path.join(__dirname, 'delete_entry.py'), staffId, cycleId]);
}

/** Sets a staff member's is_active flag directly — test-fixture-only, see
 * tests/support/set_staff_active.py. Always restore the original value. */
export function setStaffActive(staffId: string, active: boolean) {
  execFileSync(pythonBin(), [path.join(__dirname, 'set_staff_active.py'), staffId, String(active)]);
}

/** Deletes one staff member's payroll_profile_overrides row — see
 * tests/support/clear_profile_override.py. */
export function clearProfileOverride(staffId: string) {
  execFileSync(pythonBin(), [path.join(__dirname, 'clear_profile_override.py'), staffId]);
}
