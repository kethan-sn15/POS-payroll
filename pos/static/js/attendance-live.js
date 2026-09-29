/*
 * Live-reflects a login-page barcode scan (routes/attendance_kiosk.py) on
 * the admin Attendance dashboard (templates/payroll/attendance.html)
 * without a manual page reload.
 *
 * Polling, not a socket/SSE push: nothing in this codebase uses
 * Flask-SocketIO or Server-Sent Events (confirmed before this feature was
 * built), so adding one just for this would be new infrastructure for a
 * single page. Polling every few seconds needs zero new dependencies and
 * is simple enough to review/roll back in isolation, per the Step 3 scope.
 *
 * Deliberately narrow in what it patches: only rows whose <tr> is marked
 * data-clock-state="normal" are ever touched (see attendance.html's
 * comment on that attribute) — a row currently showing On Leave/On Break
 * is left completely alone, since a poll response can only ever represent
 * a plain Clocked In/Clocked Out/Not Clocked In state (attendance_records is
 * the only table a kiosk scan can write to).
 */
(function () {
    'use strict';

    var POLL_INTERVAL_MS = 5000;
    var timerId = null;
    var lastSince = null; // server_time from the most recent successful poll

    function statusBadgeClass(status) {
        if (status === 'in') return 'clock-status-in';
        if (status === 'out') return 'clock-status-out';
        return 'clock-status-pending';
    }

    function statusLabel(status) {
        // Must exactly match the server-rendered badge text in
        // templates/payroll/attendance.html's initial page load — this is
        // what that same badge is live-patched to on the next poll tick.
        if (status === 'in') return 'Clocked In';
        if (status === 'out') return 'Clocked Out';
        return 'Not Clocked In';
    }

    function applyUpdate(update) {
        var row = document.querySelector('[data-staff-row="' + update.staff_id + '"]');
        if (!row) return; // e.g. a different location filter is active — nothing to patch
        if (row.getAttribute('data-clock-state') !== 'normal') return; // On Leave/On Break — never override

        var cell = row.querySelector('[data-clockinout-cell]');
        if (!cell) return;

        var badgeHtml = '<span class="badge clock-status-badge ' + statusBadgeClass(update.status) + '">'
            + statusLabel(update.status) + '</span>';
        var logTimesHtml = '<div class="log-times">' + update.log_times
            + (update.auto_closed ? ' <span class="auto-flag" title="Automatically logged out at shift end">Auto</span>' : '')
            + '</div>';
        cell.innerHTML = '<div class="d-inline-flex flex-column align-items-center gap-1">' + badgeHtml + logTimesHtml + '</div>';

        var hoursCell = row.querySelector('.working-hours-cell');
        if (hoursCell) hoursCell.textContent = update.working_hours;
    }

    function poll(opts) {
        var params = new URLSearchParams({ date: opts.selectedDate });
        if (opts.locationFilter) params.set('location', opts.locationFilter);
        if (lastSince) params.set('since', lastSince);

        fetch(opts.updatesUrl + '?' + params.toString(), { headers: { 'X-Requested-With': 'XMLHttpRequest' } })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (data) {
                if (!data || !data.success) return;
                (data.updates || []).forEach(applyUpdate);
                lastSince = data.server_time;
            })
            .catch(function () {
                // Silent — a single failed poll tick just tries again next
                // interval; the page's own full-load data is never touched,
                // so there's nothing to roll back or show an error for.
            });
    }

    // Only polls while the tab is actually visible, so a background/minimized
    // tab isn't quietly hammering the endpoint. Resumes immediately (rather
    // than waiting out a stale interval) when the tab becomes visible again.
    function start(opts) {
        function tick() { poll(opts); }
        function schedule() {
            stop();
            tick();
            timerId = window.setInterval(tick, POLL_INTERVAL_MS);
        }
        document.addEventListener('visibilitychange', function () {
            if (document.hidden) {
                stop();
            } else {
                schedule();
            }
        });
        if (!document.hidden) schedule();
    }

    function stop() {
        if (timerId) {
            window.clearInterval(timerId);
            timerId = null;
        }
    }

    window.AttendanceLive = { start: start, stop: stop };
})();

