"""Session-attribution & shared-inbox concurrency guard (stdlib only).

Prevents cross-trial attribution races when driving CLI front doors that write
transcripts into a shared session directory (see org improvement draft
2026-08-26 and CARD-RE-GATE-2026-08-25 RCA).
"""
import json
import os
import time


DEFAULT_SESSIONS_DIR = os.path.expanduser("~/.local/share/liam/sessions")


def sessions_dir():
    """Resolve the session transcript directory, favoring per-trial isolation."""
    return (
        os.environ.get("DELEGATION_BENCH_SESSIONS_DIR")
        or os.environ.get("LIAM_SESSIONS_DIR")
        or DEFAULT_SESSIONS_DIR
    )


def snapshot_sessions(sdir=None):
    """Return {filename: (mtime_ns, size)} for existing .jsonl transcripts."""
    sdir = sdir or sessions_dir()
    snap = {}
    if not os.path.isdir(sdir):
        return snap
    for name in sorted(os.listdir(sdir)):
        if not name.endswith(".jsonl"):
            continue
        fp = os.path.join(sdir, name)
        try:
            st = os.stat(fp)
            snap[name] = (st.st_mtime_ns, st.st_size)
        except OSError:
            continue
    return snap


def _first_user_message(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("kind") == "user_message" or rec.get("type") == "user_message":
                    return str(rec.get("content") or rec.get("text") or "")
    except OSError:
        return None
    return None


def detect_foreign_sessions(before_snap, sdir=None, task_probe=""):
    """Return new or concurrently modified .jsonl files not matching task_probe."""
    sdir = sdir or sessions_dir()
    foreign = []
    if not os.path.isdir(sdir):
        return foreign
    after_snap = snapshot_sessions(sdir)
    for name, sig in after_snap.items():
        if name in before_snap and before_snap[name] == sig:
            continue
        first = _first_user_message(os.path.join(sdir, name))
        if task_probe and first and task_probe in first:
            continue
        foreign.append(name)
    return foreign


def match_session_by_task(
    task_text,
    before_names,
    sdir=None,
    retries=20,
    sleep_s=0.5,
    strict_shared=False,
    before_snap=None,
):
    """Locate the single session transcript matching task_text[:40].

    Never falls back to picking the newest file in a shared inbox, because
    concurrent traffic produces silent cross-task attribution errors.
    """
    sdir = sdir or sessions_dir()
    probe = (task_text or "")[:40]
    before_set = set(before_names)
    for attempt in range(retries):
        if not os.path.isdir(sdir):
            time.sleep(sleep_s)
            continue
        new_files = sorted(
            f for f in os.listdir(sdir) if f.endswith(".jsonl") and f not in before_set
        )
        matched = []
        foreign = []
        for fname in new_files:
            fp = os.path.join(sdir, fname)
            first = _first_user_message(fp)
            if probe and first and probe in first:
                matched.append(fp)
            else:
                foreign.append(fname)
        if strict_shared and (foreign or (before_snap is not None and detect_foreign_sessions(before_snap, sdir, probe))):
            raise RuntimeError(
                f"Shared session inbox had concurrent non-bench activity: {foreign or 'modified-existing'}"
            )
        if len(matched) == 1:
            return matched[0]
        if len(matched) > 1:
            if strict_shared:
                raise RuntimeError(
                    f"Ambiguous session attribution for probe {probe!r}: {[os.path.basename(p) for p in matched]}"
                )
            return matched[-1]
        if not new_files and attempt > 8:
            break
        time.sleep(sleep_s)
    return None
