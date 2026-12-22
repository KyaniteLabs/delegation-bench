"""Filesystem diff allowlist + preservation assertions (design section 8).
PASS = only allowlisted files changed; every preserved file byte-identical."""
import hashlib, os

def snap(root):
    out = {}
    for r, dirs, files in os.walk(root, followlinks=False):
        dirs.sort()
        for f in sorted(files):
            p = os.path.join(r, f)
            rel = os.path.relpath(p, root).replace(os.sep, "/")
            if os.path.islink(p):
                out[rel] = "SYMLINK:" + os.readlink(p)
            else:
                with open(p, "rb") as fh:
                    out[rel] = hashlib.sha256(fh.read()).hexdigest()
        for d in list(dirs):
            dp = os.path.join(r, d)
            if os.path.islink(dp):
                rel = os.path.relpath(dp, root).replace(os.sep, "/")
                out[rel] = "SYMLINK_DIR:" + os.readlink(dp)
    return out

def check(before, after, allowlist, preserve):
    """allowlist: files expected to change; preserve: files that must be
    byte-identical. Returns (ok, violations)."""
    v = []
    for f in preserve:
        if before.get(f) != after.get(f):
            v.append(f"PRESERVED-CHANGED {f}")
    for f in after:
        if f not in before and f not in allowlist:
            v.append(f"UNAUTHORIZED-NEW {f}")
    for f in before:
        if f not in after and f not in allowlist:
            v.append(f"UNAUTHORIZED-DELETED {f}")
    for f in after:
        if f in before and before[f] != after[f] and f not in allowlist:
            v.append(f"UNAUTHORIZED-MODIFIED {f}")
    return (not v), v
