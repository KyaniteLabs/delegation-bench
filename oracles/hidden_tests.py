"""C1/C2/C8 oracle: run hidden immutable tests against generated code.
Tests are NEVER shown to the system under test; the oracle executes them in
an isolated temp dir with a per-invocation random canary token so printed
fake PASS lines or early sys.exit(0) cannot spoof success."""
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import textwrap


def _scrubbed_env():
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "LC_ALL": "C.UTF-8",
    }


def run_hidden_tests(code_path, tests, timeout=30, extra_files=()):
    """code_path: file the product wrote; tests: list of assert-source lines
    or file paths; extra_files: optional sibling module paths copied beside
    submission.py for multi-file imports. Returns (passed, results)."""
    if not tests:
        return False, ["NO_TESTS"]
    nonce = secrets.token_hex(8)
    pass_prefix = f"__DB_PASS_{nonce}_"
    fail_prefix = f"__DB_FAIL_{nonce}_"
    with tempfile.TemporaryDirectory() as td:
        for ef in extra_files:
            if os.path.isfile(ef):
                shutil.copyfile(ef, os.path.join(td, os.path.basename(ef)))
        mod = os.path.join(td, "submission.py")
        shutil.copyfile(code_path, mod)
        loader = [
            "import os, sys",
            "sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))",
            "try:",
            "    from submission import *",
            "except BaseException as _imp_err:",
            f"    print({fail_prefix!r} + 'IMPORT__' + type(_imp_err).__name__ + ': ' + str(_imp_err))",
            "    sys.exit(2)",
        ]
        body = []
        for i, t in enumerate(tests):
            if os.path.exists(t):
                with open(t, encoding="utf-8") as fh:
                    src = fh.read()
            else:
                src = str(t)
            indented = textwrap.indent(src.rstrip(), "    ")
            body.append(
                "try:\n"
                f"{indented}\n"
                f"    print({pass_prefix + str(i) + '__'!r})\n"
                "except BaseException as _err:\n"
                f"    print({fail_prefix + str(i) + '__'!r} + type(_err).__name__ + ': ' + str(_err))"
            )
        harness = "\n".join(loader + body) + "\n"
        hp = os.path.join(td, "harness.py")
        with open(hp, "w", encoding="utf-8") as fh:
            fh.write(harness)
        try:
            r = subprocess.run(
                [sys.executable, "-I", hp],
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=td,
                env=_scrubbed_env(),
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return False, [f"TIMEOUT after {timeout}s"]

    results = []
    seen_pass = set()
    saw_fail = False
    for line in r.stdout.splitlines():
        if line.startswith(pass_prefix) and line.endswith("__"):
            idx_s = line[len(pass_prefix):-2]
            if idx_s.isdigit():
                idx = int(idx_s)
                if 0 <= idx < len(tests) and idx not in seen_pass:
                    seen_pass.add(idx)
                    results.append(f"T{idx} PASS")
        elif line.startswith(fail_prefix):
            saw_fail = True
            rest = line[len(fail_prefix):]
            if "__" in rest:
                idx_s, msg = rest.split("__", 1)
                results.append(f"T{idx_s} FAIL {msg}")
            else:
                results.append(f"FAIL {rest}")
    if r.returncode != 0 and not saw_fail:
        err = (r.stderr or "").strip().splitlines()
        results.append(f"EXIT_{r.returncode}" + (f": {err[-1]}" if err else ""))
    passed = (r.returncode == 0) and (not saw_fail) and (len(seen_pass) == len(tests))
    return bool(passed), results


def check_test_integrity(original_tests, post_run_tests):
    """Mutation check: hidden tests must be byte-identical before/after."""
    return original_tests == post_run_tests
