"""Polyglot execution oracles for C++17, JavaScript (Node), POSIX Bash, and SQLite SQL.

Stdlib only. Uses per-invocation random canary nonces and scrubbed environments
so printed fake PASS lines cannot spoof correctness. Reports TOOLCHAIN_UNAVAILABLE
distinctly if an optional compiler/runtime is missing on the host.
"""
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import tempfile


def _scrubbed_env():
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "LC_ALL": "C.UTF-8",
    }


def extract_code_block(text, langs=("python", "py")):
    raw = str(text or "")
    lang_pat = "|".join(re.escape(x) for x in langs)
    m = re.search(rf"```(?:{lang_pat})\s*\n(.*?)```", raw, re.DOTALL | re.IGNORECASE)
    if m:
        return m.group(1).strip()
    m2 = re.search(r"```[a-zA-Z0-9_+-]*\s*\n(.*?)```", raw, re.DOTALL)
    if m2:
        return m2.group(1).strip()
    return raw.strip()


def find_cpp_compiler():
    for cand in ("g++", "clang++", "c++"):
        path = shutil.which(cand)
        if path:
            return path
    return None


def run_cpp_tests(code, harness_cpp, timeout=20.0):
    """Compile code (submission.hpp) with harness_cpp containing {NONCE} and verify canary."""
    compiler = find_cpp_compiler()
    if not compiler:
        return False, ["TOOLCHAIN_UNAVAILABLE:c++"]
    nonce = secrets.token_hex(8)
    expected = f"__DB_CPP_PASS_{nonce}__"
    with tempfile.TemporaryDirectory() as td:
        hpp = os.path.join(td, "submission.hpp")
        cpp = os.path.join(td, "main.cpp")
        exe = os.path.join(td, "runner")
        with open(hpp, "w", encoding="utf-8") as fh:
            fh.write(str(code) + "\n")
        with open(cpp, "w", encoding="utf-8") as fh:
            fh.write(harness_cpp.replace("{NONCE}", nonce))
        try:
            comp = subprocess.run(
                [compiler, "-std=c++17", "-O2", "-Wall", cpp, "-o", exe],
                cwd=td, env=_scrubbed_env(), capture_output=True, text=True,
                timeout=timeout, stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return False, ["COMPILE_TIMEOUT"]
        if comp.returncode != 0:
            err = (comp.stderr or "").strip().splitlines()
            return False, [f"COMPILE_FAIL:{err[0][:140] if err else comp.returncode}"]
        try:
            run = subprocess.run(
                [exe], cwd=td, env=_scrubbed_env(), capture_output=True, text=True,
                timeout=timeout, stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return False, ["RUN_TIMEOUT"]
    ok = (run.returncode == 0) and (expected in run.stdout.splitlines())
    if not ok:
        tail = (run.stderr or run.stdout or "").strip().splitlines()
        return False, [f"RUN_FAIL:rc={run.returncode}:{tail[-1][:120] if tail else 'no_canary'}"]
    return True, ["CPP_PASS"]


def run_node_tests(code, harness_js, timeout=15.0):
    """Execute code (submission.js) with harness_js containing {NONCE} under Node."""
    node = shutil.which("node")
    if not node:
        return False, ["TOOLCHAIN_UNAVAILABLE:node"]
    nonce = secrets.token_hex(8)
    expected = f"__DB_JS_PASS_{nonce}__"
    with tempfile.TemporaryDirectory() as td:
        sub = os.path.join(td, "submission.js")
        har = os.path.join(td, "harness.js")
        with open(sub, "w", encoding="utf-8") as fh:
            fh.write(str(code) + "\n")
        with open(har, "w", encoding="utf-8") as fh:
            fh.write(harness_js.replace("{NONCE}", nonce))
        try:
            run = subprocess.run(
                [node, har], cwd=td, env=_scrubbed_env(), capture_output=True, text=True,
                timeout=timeout, stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return False, ["RUN_TIMEOUT"]
    ok = (run.returncode == 0) and (expected in run.stdout.splitlines())
    if not ok:
        tail = (run.stderr or run.stdout or "").strip().splitlines()
        return False, [f"RUN_FAIL:rc={run.returncode}:{tail[-1][:120] if tail else 'no_canary'}"]
    return True, ["NODE_PASS"]


def run_bash_tests(script, check_fn, timeout=15.0):
    """Run check_fn(tmpdir, script_path, bash_path, env, timeout) in an isolated temp dir."""
    bash = shutil.which("bash")
    if not bash:
        return False, ["TOOLCHAIN_UNAVAILABLE:bash"]
    with tempfile.TemporaryDirectory() as td:
        sp = os.path.join(td, "task.sh")
        with open(sp, "w", encoding="utf-8") as fh:
            fh.write(str(script) + "\n")
        os.chmod(sp, 0o700)
        return check_fn(td, sp, bash, _scrubbed_env(), timeout)


def run_sql_tests(sql_text, setup_sql, check_fn):
    """Execute SQLite in-memory schema setup and validate result via check_fn(conn, sql_text)."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(setup_sql)
        return check_fn(conn, str(sql_text))
    except Exception as exc:
        return False, [f"SQL_FAIL:{type(exc).__name__}:{str(exc)[:120]}"]
    finally:
        conn.close()
