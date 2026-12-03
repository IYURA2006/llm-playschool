"""Batch assignment for the Prolific study.

A sitting is one whole curated BATCH: one game, with models deliberately
MIXED inside it, 3-9 transcripts.
The count is chosen so the sitting is about 20 minutes of real work, using
modelled annotator time rather than turn count (see batch_plan.json). Each
batch is completed independently by COVERAGE_TARGET annotators.

A reservation is a placeholder row in db.py's `annotations` table — its
UNIQUE(game_slug, annotator_id, condition) constraint is what makes the claim
stick under concurrent Prolific traffic.

Two rules do the real work:

  * A participant may take at most MAX_BATCHES batches.
  * A participant may never be offered a batch holding an INSTANCE they have
    already rated, under any model. Each instance appears four times in the
    corpus, once per model, and all four show the same game state, so a second
    rating would not be independent of the first — which is the whole point of
    collecting three. _pick_batch skips the entire batch on any overlap rather
    than dropping the one transcript; see _instances_held.

This module is files + database only. It deliberately does not import
annotation: batch membership comes from study_set (which reads the manifest),
so picking cannot depend on transcript discovery. preflight() is where the
"do these transcripts actually exist on disk" question is asked, once, at boot.
"""

import collections
import os
import random
from datetime import datetime, timedelta

import db
import prolific_sync
import study_profile
import study_set

# Independent annotators before a transcript is "covered": 3 in the main study,
# 2 in the pilot. Read from the profile GAMES_DIR selects.
COVERAGE_TARGET = study_profile.ACTIVE.coverage_target
CONDITION = "hybrid"    # the only condition the general study ever assigns

# How long a reservation holds its place with no activity. Every save renews it
# for the whole sitting (db._touch_session), so this is time with nothing saved
# at all, not time spent on the batch. An hour used to be too short, but that
# was before saves renewed the lease: a long batch went stale under someone
# still working on it.
STALE_AFTER_MINUTES = 60

# The same, for a sitting in which nothing has been saved yet: someone who
# pressed Start and left. Prolific reopens their place as soon as they return
# the submission, and keeps sending people to it for as long as this app still
# counts them - a pilot participant waited half an hour that way. The clock
# restarts when the practice round ends (db.touch_claims), so it only ever
# measures time on the first real transcript.
UNTOUCHED_STALE_AFTER_MINUTES = 25

# Total batches one participant may complete. A returning PID gets a batch
# sharing no instance with anything they have already rated, until this limit.
#
# Mirrored as "Average sessions per annotator" in the cost model
# (prolific_cost_final_with_abort_analysis_rerun1.xlsx, Assumptions!B15). Change
# both together: the two drifting apart is what produced a headline cost that
# was wrong for weeks. Note the spreadsheet uses this CAP as if it were the
# mean, so its headcount is a floor. 8 in the main study; the pilot's value is
# its own batch count (see study_profile).
MAX_BATCHES = study_profile.ACTIVE.max_batches

# Every batched transcript, read from the manifest rather than from disk, so it
# does not depend on GAMES_DIR. preflight() checks the two agree.
POOL_SLUGS = tuple(sorted(
    s for members in study_set.BATCH_MEMBERS.values() for s in members))

# Says to return, not to wait. Nobody can tell from here when a place will
# come free, and "check back later" kept a paid participant on an open
# submission for half an hour.
NO_TASKS_MESSAGE = (
    "Thank you for your interest — every set of games in this study is taken "
    "at the moment, so there is nothing for you to do here. Please return "
    "this submission on Prolific rather than waiting. If a place opens, "
    "Prolific will offer the study again."
)

# No work in THIS submission, so the right action is to return it, not to
# complete it - a completion link here would claim payment for nothing. Work
# they already finished was paid through its own submission.
CAP_MESSAGE = (
    f"Thank you — you've completed the maximum of {MAX_BATCHES} sets of "
    f"games for this study, so there's nothing further for you to do. We're "
    f"very grateful for your work. Please return this submission on Prolific "
    f"rather than waiting; the work you already finished is unaffected."
)

# Different from NO_TASKS_MESSAGE on purpose. Work remains, but every still-open
# batch holds an instance this person has already rated, so "check back later"
# would never come true for them.
EXHAUSTED_MESSAGE = (
    "Thank you — you've already completed every set of games available to "
    "you in this study. There's nothing further for you to do, so please "
    "return your submission on Prolific rather than waiting."
)

# Why _pick_batch found nothing.
NOTHING_OPEN = "no_open"            # the study itself is finished
ANNOTATOR_EXHAUSTED = "exhausted"   # work remains, but none of it is theirs

Pick = collections.namedtuple("Pick", "batch_id slugs reason")


def _stale_cutoff():
    """ISO string in the same naive-local format every timestamp in this app
    uses (see db.coverage_counts) — mixing formats breaks the comparison."""
    return (datetime.now() - timedelta(minutes=STALE_AFTER_MINUTES)).isoformat()


def _untouched_cutoff():
    """The later cutoff for sittings with nothing saved; same format."""
    return (datetime.now()
            - timedelta(minutes=UNTOUCHED_STALE_AFTER_MINUTES)).isoformat()


def _instances_held(slugs):
    """Game instances this participant has already been reserved, as
    (game, experiment, instance) — deliberately ignoring which model.

    A batch mixes models, so the same instance appears in the pool four times
    with four different transcripts. All four show the same game state, so
    someone who rated one must never be offered another: the second rating
    would not be independent of the first, and independence is the whole point
    of collecting three.

    Derived from the slugs they hold, not from annotations.template_id. The
    stamped column is the historical answer; batches.csv is the current one.
    """
    held = set()
    for slug in slugs:
        d = study_set.DIMENSIONS.get(slug)
        if d and d.get("game"):
            held.add((d["game"], d.get("experiment", ""), d.get("instance", "")))
    return held


def _pick_batch(counts, coverage_target, exclude_instances=(), exclude_slugs=(),
                rng=None, batch_members=None, batch_instances=None):
    """Choose one batch. Pure: no database, no disk, everything injectable.

    Returns a Pick. `slugs` holds the batch's still-under-covered members in
    POSITION order and is empty exactly when `reason` is set, so `bool(slugs)`
    is the success test and `reason` distinguishes the two dead ends.

    A batch's coverage is the coverage of its WEAKEST transcript. prune_over_
    covered deletes individual rows, so a batch really can sit at 12/13 — and
    any average- or any-member definition would call that finished and strand
    the last transcript at 2 ratings forever.
    """
    rng = rng or random.Random()
    # Read at call time, not as a default argument: defaults are bound at def
    # time, which made the old version unpatchable from the tests.
    if batch_members is None:
        batch_members = study_set.BATCH_MEMBERS
    exclude_instances = set(exclude_instances)
    exclude_slugs = set(exclude_slugs)

    # Injectable like batch_members, so this stays a pure function: the tests
    # drive it with made-up batches that are in no manifest.
    if batch_instances is None:
        batch_instances = {b: study_set.instances_of(b) for b in batch_members}

    anything_open = False
    eligible = []
    for batch_id, members in batch_members.items():
        under = [s for s in members if counts.get(s, 0) < coverage_target]
        if not under:
            continue                        # this batch is finished
        anything_open = True
        # Skip the whole batch if ANY of its instances is one they have already
        # rated, under any model. Dropping just that transcript would leave a
        # short sitting and still risk the rest of the batch being re-offered.
        if batch_instances.get(batch_id, frozenset()) & exclude_instances:
            continue
        needed = [s for s in under if s not in exclude_slugs]
        if not needed:
            continue                        # belt-and-braces; the rule above covers it
        # Send intact batches out before partly covered ones, so short sittings
        # land at the end instead of paying a full sitting for two transcripts.
        eligible.append((min(counts.get(s, 0) for s in under),
                         -len(under), batch_id, needed))

    if not eligible:
        return Pick(None, [],
                    ANNOTATOR_EXHAUSTED if anything_open else NOTHING_OPEN)

    rng.shuffle(eligible)                   # random tie-break …
    eligible.sort(key=lambda e: e[:2])      # … preserved: sort the KEY, not the
                                            # whole tuple, or batch_id would
                                            # break every tie alphabetically.
    _level, _n, batch_id, needed = eligible[0]
    return Pick(batch_id, needed, None)


def _resume_target(summary):
    """(session_to_resume, completed_count) from db.session_summary rows.
    session_to_resume is None once every sitting on file is complete."""
    unfinished = next((idx for idx, total, done in summary if done < total), None)
    completed = sum(1 for _, total, done in summary if done >= total and total)
    return unfinished, completed


def current_session_index(annotator_id, condition=CONDITION):
    """1-based index of the sitting this participant is currently in. Call it
    AFTER build_playlist_for so a freshly reserved batch is counted — stamped
    onto each row as session metadata. (It used to gate the practice round;
    that now hangs off db.has_completed_practice, which survives a reload.)"""
    summary = db.session_summary(annotator_id, condition=condition)
    resume_idx, _ = _resume_target(summary)
    if resume_idx is not None:
        return resume_idx
    return max((idx for idx, _, _ in summary), default=0) + 1


def _log_short_sitting(annotator_id, session_index, batch_id, playlist):
    """The only way a sitting can now be shorter than its curated batch is that
    coverage or pruning removed members. Worth a line: it means someone is being
    paid a full sitting's rate for part of one."""
    n_members = len(study_set.BATCH_MEMBERS.get(batch_id, ()))
    if n_members and len(playlist) < n_members:
        print(f"assignment: sitting {session_index} for {annotator_id!r} is "
              f"{len(playlist)} of {batch_id}'s {n_members} transcripts — the "
              f"rest already reached COVERAGE_TARGET.")


def build_playlist_for(annotator_id, condition=CONDITION, submission_id=None,
                       reserve=True):
    """Entry point for a Prolific PID. Returns (playlist, error_message).

    `reserve=False` is the page-load call: it hands back a sitting that
    already exists, but claims nothing new. If a batch is free it returns
    ([], None) - "there is work, press Start" - and the Start click makes the
    reserving call. Reserving at page load let anyone who opened the link and
    closed it again hold a place.

    Before anyone is told there is nothing for them, Prolific is asked whether
    the people holding the places are still there (prolific_sync), and the
    attempt is repeated once if any of them turned out to be gone.
    """
    playlist, message = _build_playlist_once(annotator_id, condition,
                                             submission_id, reserve)
    if message in (NO_TASKS_MESSAGE, EXHAUSTED_MESSAGE) and prolific_sync.enabled():
        # Outside the advisory lock: this talks to Prolific over the network.
        if prolific_sync.reconcile(condition, _stale_cutoff(), _untouched_cutoff()):
            playlist, message = _build_playlist_once(annotator_id, condition,
                                                     submission_id, reserve)
    return playlist, message


def _build_playlist_once(annotator_id, condition, submission_id, reserve):
    """One attempt at build_playlist_for, without the Prolific check.

    One call reserves at most one batch. Resumes an unfinished sitting rather
    than re-picking, so the games cannot change under someone mid-sitting.

    `submission_id` is Prolific's SESSION_ID, one per submission. With it, one
    submission is one sitting: a link reopened after its sitting is finished
    gets that same sitting back, complete, and reserves nothing - the caller
    sees every game done and shows the completion link. Without it (no id in
    the link, or a database that has no column to keep it in) every visit after
    a finished sitting starts the next one, which is the only thing that can be
    done when the two cases cannot be told apart.
    """
    submission_id = (submission_id or "").strip() or None
    if submission_id and not db.has_session_id_column():
        submission_id = None

    summary = db.session_summary(annotator_id, condition=condition)
    resume_idx, completed = _resume_target(summary)
    # Nothing to write for a capped-out participant, so skip the lock. Not when
    # a submission id came with them: the sitting that took them to the cap may
    # be the very one this link belongs to, and they are owed its link.
    if resume_idx is None and completed >= MAX_BATCHES and not submission_id:
        return [], CAP_MESSAGE

    playlist, reason, picked_batch, new_idx = None, None, None, None
    available = False
    with db.write_transaction() as conn:
        # Re-read under the lock, or two tabs would each reserve a batch.
        summary = db.session_summary(annotator_id, condition=condition, conn=conn)
        resume_idx, completed = _resume_target(summary)

        if submission_id:
            own = db.session_for_submission(annotator_id, submission_id,
                                            condition, conn=conn)
            done_sittings = {idx for idx, total, done in summary
                             if total and done >= total}
            if own in done_sittings:
                # Finished, and back on the same submission's link. Hand the
                # finished sitting back untouched; reserving another here is
                # what used to leave people facing a second sitting when all
                # they wanted was the link they had closed.
                return db.assigned_games(annotator_id, condition=condition,
                                         session_index=own, conn=conn), None

        if resume_idx is not None:
            db.prune_over_covered(annotator_id, condition, resume_idx,
                                  COVERAGE_TARGET, conn=conn)
            # The prune can empty the sitting; then we fall through to a fresh
            # pick, and the voided sitting costs no cap slot.
            summary = db.session_summary(annotator_id, condition=condition, conn=conn)
            resume_idx, completed = _resume_target(summary)

        if resume_idx is not None:
            playlist = db.assigned_games(annotator_id, condition=condition,
                                         session_index=resume_idx, conn=conn)
            # An unfinished sitting answers to whichever submission finishes it.
            db.stamp_submission(annotator_id, condition, resume_idx,
                                submission_id, conn=conn)

        elif completed < MAX_BATCHES:
            new_idx = max((idx for idx, _, _ in summary), default=0) + 1
            counts = db.coverage_counts(condition, stale_before=_stale_cutoff(),
                                        untouched_before=_untouched_cutoff(),
                                        conn=conn)
            held = db.reserved_slugs(annotator_id, conn=conn)
            pick = _pick_batch(counts, COVERAGE_TARGET,
                               exclude_instances=_instances_held(held),
                               exclude_slugs=held)
            reason = pick.reason
            if pick.slugs and not reserve:
                available = True
            elif pick.slugs:
                picked_batch = pick.batch_id
                # There is no position column. Order survives only by
                # convention: members are sorted at load, the filters keep
                # order, rows are inserted in list order and read back by id.
                db.reserve_games(
                    annotator_id, condition, pick.slugs,
                    session_index=new_idx, conn=conn,
                    batch_id=pick.batch_id,
                    dims_by_slug={s: study_set.dimensions(s) for s in pick.slugs},
                    prolific_session_id=submission_id,
                )
                # Read back rather than building the list here, so both paths
                # return the same shape. ON CONFLICT DO NOTHING also means an
                # inline list could name a row that was never written.
                playlist = db.assigned_games(annotator_id, condition=condition,
                                             session_index=new_idx, conn=conn)

    if playlist:
        if picked_batch:
            _log_short_sitting(annotator_id, new_idx, picked_batch, playlist)
        return playlist, None
    if available:
        return [], None
    if completed >= MAX_BATCHES:
        return [], CAP_MESSAGE
    if reason == ANNOTATOR_EXHAUSTED:
        return [], EXHAUSTED_MESSAGE
    return [], NO_TASKS_MESSAGE


def preflight():
    """Problems that must be fixed before recruiting. Returns a list; empty is
    clean. Call at boot — this module no longer imports annotation, so nothing
    else checks that the batched transcripts actually exist under GAMES_DIR,
    and the failure would otherwise land on a participant AFTER their rows were
    reserved."""
    problems = list(study_set.validate())
    try:
        import annotation
    except Exception as exc:                                  # pragma: no cover
        return problems + [f"cannot import annotation: {exc!r}"]

    missing = [s for s in POOL_SLUGS if annotation.slug_to_path(s) is None]
    if missing:
        problems.append(
            f"{len(missing)}/{len(POOL_SLUGS)} batched transcripts do not "
            f"resolve under GAMES_DIR={study_profile.GAMES_DIR!r} "
            f"(e.g. {missing[0]}) — the app is pointed at the wrong tree")
    if len(study_set.TEMPLATE_BATCHES) < MAX_BATCHES:
        problems.append(
            f"MAX_BATCHES={MAX_BATCHES} exceeds the "
            f"{len(study_set.TEMPLATE_BATCHES)} templates available, so a "
            f"participant could never reach the cap")
    return problems


if __name__ == "__main__":
    import json
    print(json.dumps(study_set.summary(), indent=2))
    probs = preflight()
    print(f"\npreflight(): {len(probs)} problem(s)")
    for p in probs[:20]:
        print("  -", p)
