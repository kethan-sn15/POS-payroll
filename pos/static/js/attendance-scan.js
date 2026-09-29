/*
 * "Mark Attendance" barcode scan panel on the Employee Portal login page
 * (templates/portal/login.html). Talks only to routes/attendance_kiosk.py's
 * unauthenticated POST /attendance/scan — never touches the password
 * sign-in form or its session at all.
 *
 * Uses ZXing (vendored: static/vendor/zxing/zxing-browser.min.js, global
 * `ZXingBrowser`) over the browser's own getUserMedia camera access.
 * Camera permission is only ever requested once the employee actually
 * clicks "Mark Attendance" — never on a plain page load, so a normal
 * password-login visit never triggers a camera prompt.
 *
 * A decoded scan's result is shown as a full overlay ON the still-live
 * camera feed for RESULT_DISPLAY_MS (5s) — "Attendance Marked" / "Not
 * Marked" / "Please Wait" — rather than a small banner, so whether the
 * scan actually did anything is unambiguous at a glance, the way a real
 * kiosk/turnstile confirmation screen reads. The camera itself is never
 * paused or stopped for this — only visually covered — so it's instantly
 * ready for the next person the moment the overlay clears.
 *
 * The wait is neither silent nor mandatory: a depleting countdown ring +
 * number shows exactly how long is left, and a Skip button dismisses the
 * result immediately — both end at the exact same "back to live scanning"
 * state (_finishResult), so skipping is just that same dismissal happening
 * early instead of at 0s. Matters most at a busy shared kiosk, where the
 * next person shouldn't have to stand there for a full 5s every time.
 *
 * Known, accepted limitation: this only verifies that a valid barcode was
 * shown to the camera, not who is holding it (a photographed/copied
 * barcode would read the same as the real card). Not solved here — see
 * the Step 2 design note.
 */
(function () {
    'use strict';

    var RESULT_DISPLAY_MS = 5000;
    var COUNTDOWN_TICK_MS = 100; // ring update granularity; the number itself only changes once/second

    // status (from routes/attendance_kiosk.py's JSON) -> overlay presentation.
    // `marked` drives both the icon color and the headline wording, so
    // "was attendance actually marked?" is never ambiguous — every status
    // that writes to attendance_records is 'ok'; every status that
    // deliberately does NOT write is 'warn'/'err'.
    var STATUS_DISPLAY = {
        check_in: { kind: 'ok', title: 'Attendance Marked', icon: 'ri-checkbox-circle-fill' },
        check_out: { kind: 'ok', title: 'Attendance Marked', icon: 'ri-checkbox-circle-fill' },
        blocked: { kind: 'warn', title: 'Not Marked', icon: 'ri-error-warning-fill' },
        already_checked_out: { kind: 'warn', title: 'Not Marked', icon: 'ri-error-warning-fill' },
        cooldown: { kind: 'warn', title: 'Please Wait', icon: 'ri-time-line' },
        rate_limited: { kind: 'warn', title: 'Please Wait', icon: 'ri-time-line' },
        not_recognized: { kind: 'err', title: 'Card Not Recognized', icon: 'ri-close-circle-fill' },
        error: { kind: 'err', title: 'Error', icon: 'ri-close-circle-fill' },
    };
    var DEFAULT_DISPLAY = { kind: 'err', title: 'Not Marked', icon: 'ri-close-circle-fill' };

    var state = {
        opts: null,
        reader: null,
        controls: null,
        starting: false,
        // Bumped by stopScanner() so a startScanner() call already in
        // flight (its decodeFromVideoDevice() promise still pending) can
        // tell, once that promise resolves, whether a newer start/stop
        // cycle has since begun — see startScanner()'s myGeneration.
        generation: 0,
        active: false, // true only while the scan tab is the one currently shown — see showTab()
        processing: false, // true while a decoded code is being POSTed / its result is on screen
        countdownInterval: null,
        countdownStartedAt: null,
    };

    function showTab(showScan) {
        var o = state.opts;
        state.active = showScan;
        o.signInTabBtn.classList.toggle('active', !showScan);
        o.scanTabBtn.classList.toggle('active', showScan);
        o.signInTabBtn.setAttribute('aria-selected', String(!showScan));
        o.scanTabBtn.setAttribute('aria-selected', String(showScan));
        o.signInPanel.style.display = showScan ? 'none' : '';
        // #scanPanel's CSS default is display:none (so it's hidden before
        // this script ever runs) — clearing the inline override here
        // (i.e. '') would just fall back to that CSS default and never
        // actually show it. Needs an explicit visible value instead.
        o.scanPanel.style.display = showScan ? 'block' : 'none';

        if (showScan) {
            startScanner();
        } else {
            stopScanner();
        }
    }

    function setHint(text) {
        state.opts.hintEl.textContent = text;
    }

    function stopCountdown() {
        if (state.countdownInterval) {
            window.clearInterval(state.countdownInterval);
            state.countdownInterval = null;
        }
        state.countdownStartedAt = null;
    }

    // The one place both a natural countdown-reaches-0 and a Skip click end
    // up — dismisses the result and puts the panel back in ready-to-scan
    // state. Never called directly by an event handler except via those two
    // paths, so there's exactly one definition of "the wait is over."
    function finishResult() {
        stopCountdown();
        state.opts.videoWrapEl.classList.remove('is-result');
        state.processing = false;
        setHint('Ready to scan — align your ID card in the frame.');
    }

    function startCountdown() {
        var o = state.opts;
        state.countdownStartedAt = Date.now();

        function tick() {
            var elapsed = Date.now() - state.countdownStartedAt;
            var remaining = Math.max(0, RESULT_DISPLAY_MS - elapsed);
            var pct = (remaining / RESULT_DISPLAY_MS) * 100;
            o.resultCountdownRingEl.style.setProperty('--pct', pct);
            o.resultCountdownNumEl.textContent = String(Math.max(1, Math.ceil(remaining / 1000)));
            if (remaining <= 0) {
                finishResult();
            }
        }

        tick(); // paint the ring at 100%/"5" immediately, not after the first 100ms tick
        state.countdownInterval = window.setInterval(tick, COUNTDOWN_TICK_MS);
    }

    function showResult(status, message) {
        var o = state.opts;
        var display = STATUS_DISPLAY[status] || DEFAULT_DISPLAY;

        o.resultIconEl.className = 'scan-result-icon ' + display.kind;
        o.resultIconEl.innerHTML = '<i class="' + display.icon + '"></i>';
        o.resultTitleEl.textContent = display.title;
        o.resultSubtitleEl.textContent = message || '';
        o.videoWrapEl.classList.add('is-result');
        setHint('Showing result…');
        startCountdown();
    }

    function submitScan(employeeId) {
        state.processing = true;
        setHint('Checking…');

        fetch(state.opts.scanUrl, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ employee_id: employeeId }),
        })
            .then(function (r) { return r.json().catch(function () { return null; }); })
            .then(function (data) {
                if (!data) {
                    showResult('error', 'Network error — please try again.');
                } else {
                    showResult(data.status, data.message || '');
                }
            })
            .catch(function () {
                showResult('error', 'Network error — please try again.');
            });
    }

    function onDecodeResult(result) {
        if (!result || state.processing) return; // ignore repeat decodes of the same held-up card
        var text = (result.getText && result.getText()) || '';
        if (!text) return;
        submitScan(text.trim());
    }

    function startScanner() {
        if (state.starting || state.controls) return;
        if (typeof ZXingBrowser === 'undefined') {
            setHint('Scanner unavailable — please refresh the page.');
            return;
        }
        if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
            setHint('Camera access is not supported in this browser.');
            return;
        }

        state.starting = true;
        // Captured now, compared against state.generation once the promise
        // below settles — stopScanner() bumps state.generation, so if a
        // toggle-away-and-back happens while this request is still
        // pending, the stale attempt can tell it's been superseded instead
        // of silently adopting a camera stream for a session that already
        // ended (and, symmetrically, instead of leaving `starting` stuck
        // true and blocking the NEW attempt from ever starting).
        var myGeneration = state.generation;
        setHint('Starting camera…');
        finishResult(); // clears any leftover result/countdown from a previous session

        if (!state.reader) {
            state.reader = new ZXingBrowser.BrowserMultiFormatReader();
        }

        state.reader.decodeFromVideoDevice(undefined, state.opts.videoEl, function (result) {
            if (myGeneration !== state.generation) return; // decode from a superseded session
            onDecodeResult(result);
        }).then(function (controls) {
            if (myGeneration === state.generation) state.starting = false;
            // stopScanner() may have already run (a quick "Mark Attendance"
            // -> "Back to Sign In" click) while this promise was still
            // pending — state.controls was null then, so that stop had
            // nothing to release. Discard this late-arriving camera/decode
            // loop here instead of adopting it, so it can't keep running
            // invisibly behind the Sign In tab.
            if (!state.active || myGeneration !== state.generation) {
                try { controls.stop(); } catch (e) { /* already stopped */ }
                return;
            }
            state.controls = controls;
            setHint('Ready to scan — align your ID card in the frame.');
        }).catch(function (err) {
            if (myGeneration !== state.generation) return; // a newer session already owns `starting`/the hint
            state.starting = false;
            var name = err && err.name;
            if (name === 'NotAllowedError' || name === 'PermissionDeniedError') {
                setHint('Camera access was denied. Allow camera access in your browser and try again.');
            } else if (name === 'NotFoundError' || name === 'DevicesNotFoundError') {
                setHint('No camera was found on this device.');
            } else {
                setHint('Could not start the camera. Please try again.');
            }
        });
    }

    function stopScanner() {
        // Invalidates any startScanner() call still waiting on its camera
        // promise, and releases the `starting` lock immediately (rather
        // than leaving it stuck true until that stale promise eventually
        // settles) so a fresh startScanner() right after this can proceed.
        state.generation++;
        state.starting = false;
        finishResult();
        if (state.controls) {
            try { state.controls.stop(); } catch (e) { /* already stopped */ }
            state.controls = null;
        }
        // Belt-and-suspenders: explicitly stop any lingering media tracks so
        // the camera indicator light turns off even if the library's own
        // controls.stop() didn't fully release the stream on this browser.
        var video = state.opts && state.opts.videoEl;
        if (video && video.srcObject) {
            (video.srcObject.getTracks() || []).forEach(function (track) { track.stop(); });
            video.srcObject = null;
        }
    }

    // Live clock — display only. Ticks every second regardless of which
    // tab (Sign In / Mark Attendance) is currently showing: it's cheap
    // (two textContent writes, no network/camera involvement) and this
    // keeps the logic simple — no separate start/stop wiring tied to tab
    // switches. The value actually recorded for a scan is always the
    // SERVER's clock (routes/attendance_kiosk.py's _effective_now()), not
    // this or any other browser-side timestamp — this exists purely so
    // whoever is standing at the scanner can see it's a live, current
    // reading, not a static page.
    function tickClock() {
        var o = state.opts;
        if (!o.clockTimeEl) return;
        var now = new Date();
        o.clockTimeEl.textContent = now.toLocaleTimeString(undefined, {
            hour: '2-digit', minute: '2-digit', second: '2-digit',
        });
        if (o.clockDateEl) {
            o.clockDateEl.textContent = now.toLocaleDateString(undefined, {
                weekday: 'short', month: 'short', day: 'numeric',
            });
        }
    }

    function init(opts) {
        state.opts = opts;

        opts.scanTabBtn.addEventListener('click', function () { showTab(true); });
        opts.signInTabBtn.addEventListener('click', function () { showTab(false); });
        opts.backBtn.addEventListener('click', function () { showTab(false); });
        // Only meaningful while a result is actually showing (the button
        // sits inside the overlay, which is display:none otherwise, so it
        // can't be clicked at any other time) — always safe to call.
        opts.skipBtn.addEventListener('click', finishResult);

        tickClock(); // paint immediately, not after the first 1000ms tick
        window.setInterval(tickClock, 1000);

        // Release the camera if the employee navigates away/closes the tab
        // while the scan panel is open, and pause (not fully tear down)
        // when the tab is merely backgrounded, resuming on return — same
        // visibility discipline as attendance-live.js's polling.
        document.addEventListener('visibilitychange', function () {
            // Guard on state.active (set by showTab()), not the panel's
            // inline style — showTab() only ever sets style.display to
            // 'none' when explicitly switching AWAY from the scan tab, so
            // on a plain page load (still showing Sign In) that style is
            // '' rather than 'none', and this check would otherwise fail
            // to short-circuit and start the camera on a background/
            // foreground cycle of a plain sign-in visit.
            if (!state.active) return;
            if (document.hidden) {
                stopScanner();
            } else {
                startScanner();
            }
        });
        window.addEventListener('pagehide', stopScanner);
    }

    window.AttendanceScan = { init: init };
})();

