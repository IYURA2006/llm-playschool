#!/usr/bin/env python3
"""Ask Prolific whether the people holding places are still there.

Prolific and this app each keep their own record of who holds a place, and
nothing connects them. Prolific reopens a place the moment a submission is
returned or times out, and sends the next person. The app only lets go when
its own lease runs out (assignment.STALE_AFTER_MINUTES). In between, Prolific
sends people the app has nothing for.

reconcile() closes that gap at the one moment it matters: when someone is
about to be told there is nothing available. It asks Prolific for the status
of each submission still holding a claim and ends the lease on the ones
Prolific says are over.

    RETURNED, TIMED-OUT      gone: release
    ACTIVE, anything else    still theirs: keep
    not known to Prolific    release only if nothing was ever saved
    no answer                keep; the lease timers still apply

Off unless PROLIFIC_API_TOKEN is set (in .env). That token has full access to
the Prolific account and does not expire, so it belongs in .env on the VM and
nowhere else.

    python prolific_sync.py --check    # token + status of each live claim; changes nothing

No gradio import, and no assignment import at module scope (assignment
imports this).
"""

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

from dotenv import load_dotenv

import db

load_dotenv()

API = "https://api.prolific.com/api/v1"
TIMEOUT_SECONDS = 5

# Statuses that mean the submission is over and its place has been reopened.
# Compared after _normalise, because Prolific's own pages spell them with
# hyphens, underscores and spaces.
GONE = {"RETURNED", "TIMED-OUT"}
UNKNOWN = "UNKNOWN"     # Prolific has no submission with this id

# A burst of arrivals at a full study would otherwise each repeat the same
# questions a moment apart.
MIN_SECONDS_BETWEEN_RUNS = 30
_last_run = 0.0
_run_lock = threading.Lock()


def _token():
    return os.environ.get("PROLIFIC_API_TOKEN", "").strip()


def enabled():
    return bool(_token())


def _normalise(status):
    return str(status or "").strip().upper().replace("_", "-").replace(" ", "-")


def _get(path):
    """(http_status, parsed_json_or_None). Raises on a network failure."""
    req = urllib.request.Request(
        f"{API}{path}", headers={"Authorization": f"Token {_token()}",
                                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "null")
    except urllib.error.HTTPError as exc:
        return exc.code, None


def fetch_status(submission_id):
    """The submission's Prolific status, normalised; UNKNOWN if Prolific has no
    such submission; None if the question could not be answered at all."""
    try:
        code, body = _get(f"/submissions/{submission_id}/")
    except Exception as exc:
        print(f"prolific_sync: could not reach Prolific: {exc!r}", flush=True)
        return None
    if code == 404:
        return UNKNOWN
    if code != 200 or not isinstance(body, dict):
        print(f"prolific_sync: HTTP {code} for a submission lookup", flush=True)
        return None
    return _normalise(body.get("status")) or None


# ------------------------------------------------------------------ link check
#
# The app used to trust whatever SESSION_ID the link carried. On 2026-12-25
# participants found that editing it gave them a fresh sitting on the same paid
# submission: one person did 8 sittings on one submission, five of them under
# ids that Prolific could never have issued. check_link() asks Prolific whether
# the submission is real, belongs to this participant and is in this study.

_SUBMISSION_ID = re.compile(r"[0-9a-f]{24}")
LINK_INVALID = (
    "This link does not match a Prolific submission. Please open the study "
    "again from your Prolific dashboard rather than from a saved or edited link."
)
LINK_NOT_ACTIVE = (
    "This Prolific submission is no longer active, so a new set of games cannot "
    "be started on it. If you want to take part again, please start a new "
    "submission from your Prolific dashboard."
)
_CACHE_SECONDS = 60
_cache = {}                      # submission id -> (monotonic time, info)
_cache_lock = threading.Lock()


def _lookup(submission_id):
    """{"participant", "study_id", "status"} for a submission; UNKNOWN when
    Prolific has no such submission; None when it could not be asked."""
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(submission_id)
        if hit and now - hit[0] < _CACHE_SECONDS:
            return hit[1]
    try:
        code, body = _get(f"/submissions/{submission_id}/")
    except Exception as exc:
        print(f"prolific_sync: link check could not reach Prolific: {exc!r}", flush=True)
        return None
    if code == 404:
        info = UNKNOWN
    elif code == 200 and isinstance(body, dict):
        info = {"participant": body.get("participant") or body.get("participant_id"),
                "study_id": body.get("study_id"),
                "status": _normalise(body.get("status"))}
    else:
        print(f"prolific_sync: HTTP {code} for a link check", flush=True)
        return None
    with _cache_lock:
        _cache[submission_id] = (now, info)
    return info


def check_link(participant_id, submission_id, need_active=False):
    """(ok, message). A no-op without PROLIFIC_API_TOKEN, as before.

    need_active is for the moment a NEW sitting is about to be reserved: only a
    submission Prolific still counts as in progress may claim one. Reopening a
    finished or part-done sitting goes through without it, so nobody loses the
    way back to their completion link.

    If Prolific cannot be reached the link is let through (and logged): an
    outage on their side must not lock every participant out."""
    if not enabled():
        return True, ""
    submission_id = (submission_id or "").strip()
    if not submission_id or not _SUBMISSION_ID.fullmatch(submission_id):
        return False, LINK_INVALID
    info = _lookup(submission_id)
    if info is None:
        return True, ""
    if info == UNKNOWN or info.get("participant") != participant_id:
        print(f"prolific_sync: refused link {submission_id} for {participant_id!r} "
              f"({'unknown to Prolific' if info == UNKNOWN else 'belongs to someone else'})",
              flush=True)
        return False, LINK_INVALID
    study = os.environ.get("PROLIFIC_STUDY_ID", "").strip()
    if study and info.get("study_id") != study:
        print(f"prolific_sync: refused link {submission_id} - another study", flush=True)
        return False, LINK_INVALID
    if need_active and info.get("status") != "ACTIVE":
        print(f"prolific_sync: no new sitting on {submission_id} - it is "
              f"{info.get('status')} on Prolific", flush=True)
        return False, LINK_NOT_ACTIVE
    return True, ""


def should_release(status, untouched):
    if status in GONE:
        return True
    # An id Prolific does not know is not a submission anyone will be paid
    # for. But a wrong token or workspace could also produce a 404, so this
    # only ever gives up a claim with nothing in it.
    return status == UNKNOWN and untouched


def reconcile(condition, stale_before, untouched_before=None, fetch=None):
    """Release the claims of submissions Prolific says are over. Returns how
    many submissions were released; 0 when off, throttled, or nothing to do.

    Never call this inside db.write_transaction(): it makes network requests,
    and every other arrival would wait behind them."""
    global _last_run
    if not enabled():
        return 0
    with _run_lock:
        if time.monotonic() - _last_run < MIN_SECONDS_BETWEEN_RUNS and _last_run:
            return 0
        _last_run = time.monotonic()

    # Looked up at call time so the tests can swap it.
    fetch = fetch or fetch_status
    released = 0
    for claim in db.live_claims(condition, stale_before, untouched_before):
        sid = claim["prolific_session_id"]
        status = fetch(sid)
        if status is None:
            # Prolific is not answering. Asking about the rest would only
            # spend their timeouts too.
            break
        if should_release(status, claim["untouched"]):
            n = db.expire_claims(claim["annotator_id"], sid)
            if n:
                released += 1
                print(f"prolific_sync: released {n} unfinished row(s) of "
                      f"{claim['annotator_id']!r} - submission {sid} is "
                      f"{status} on Prolific", flush=True)
    return released


def _check():
    import assignment

    if not enabled():
        print("PROLIFIC_API_TOKEN is not set - the sync is off, and places are "
              "released by the lease timers alone.")
        return 1
    try:
        code, body = _get("/users/me/")
    except Exception as exc:
        print(f"Could not reach Prolific: {exc!r}")
        return 1
    if code in (401, 403):
        print(f"Prolific rejected the token (HTTP {code}).")
        return 1
    if code == 200:
        print(f"token ok ({(body or {}).get('email', 'account')})")
    else:
        # Not proof either way; the per-claim answers below are the real test.
        print(f"could not confirm the token (HTTP {code} from /users/me/)")

    claims = db.live_claims(assignment.CONDITION, assignment._stale_cutoff(),
                            assignment._untouched_cutoff(), limit=200)
    print(f"{len(claims)} live claim(s) with a submission id")
    for c in claims:
        status = fetch_status(c["prolific_session_id"])
        verdict = ("would release" if status and should_release(status, c["untouched"])
                   else "keep")
        print(f"  {c['annotator_id']}  {c['prolific_session_id']}  "
              f"{'untouched' if c['untouched'] else 'has work'}  "
              f"{status or 'no answer'}  -> {verdict}")
    return 0


if __name__ == "__main__":
    import sys
    if "--check" not in sys.argv[1:]:
        print(__doc__)
        raise SystemExit(0)
    raise SystemExit(_check())
