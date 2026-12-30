"""
Verify the Docker image repairs /app/data ownership before dropping to librecrawl.

Before the fix, the image ran directly as ``USER librecrawl``. When
``./data`` was bind-mounted and created by the Docker daemon as root:root,
UID 1000 could not create /app/data/users.db and startup failed with
``sqlite3.OperationalError: unable to open database file``.

The entrypoint is exercised with stub ``id``/``mkdir``/``chown``/``gosu``
commands on PATH, so no Docker or root access is needed.

Run:
    python tests/test_docker_entrypoint.py
"""

import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENTRYPOINT = os.path.join(ROOT, "docker-entrypoint.sh")
DOCKERFILE = os.path.join(ROOT, "Dockerfile")

COMPOSE_CMD = ["sh", "-c", "FLAGS=''; echo \"python main.py $FLAGS\""]


def make_stubs(tmp, uid, fail=""):
    """Create stub commands that log their invocation to tmp/log."""
    log = os.path.join(tmp, "log")
    stubs = {
        "id": f'echo {uid}',
        "mkdir": f'echo "mkdir $*" >> {log}',
        "chown": f'echo "chown $*" >> {log}',
        "find": f'echo "find $*" >> {log}',
        "gosu": f'echo "gosu HOME=$HOME" >> {log}; for a in "$@"; do echo "arg:$a" >> {log}; done',
    }
    for name, body in stubs.items():
        path = os.path.join(tmp, name)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + ("exit 1\n" if name == fail else body + "\n"))
        os.chmod(path, 0o755)
    return log


def run(uid, args, fail=""):
    tmp = tempfile.mkdtemp()
    log = make_stubs(tmp, uid, fail)
    env = dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"])
    proc = subprocess.run(["sh", ENTRYPOINT] + args, env=env,
                          capture_output=True, text=True)
    lines = open(log).read().splitlines() if os.path.exists(log) else []
    return proc, lines


def test_dockerfile():
    text = open(DOCKERFILE, "rb").read().decode()
    lines = [l.strip() for l in text.splitlines()]
    assert "gosu \\" in lines, "gosu not installed"
    i_user = lines.index("USER librecrawl")
    i_pw = lines.index("RUN playwright install")
    i_root = lines.index("USER root")
    i_entry = lines.index('ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]')
    assert i_user < i_pw < i_root < i_entry
    assert "ENV PLAYWRIGHT_BROWSERS_PATH=/home/librecrawl/.cache/ms-playwright" in lines
    assert 'CMD ["python", "main.py"]' in lines


def test_script_valid():
    data = open(ENTRYPOINT, "rb").read()
    assert b"\r" not in data, "entrypoint must use LF line endings"
    subprocess.run(["sh", "-n", ENTRYPOINT], check=True)


# Directory plus the five known names. Anything else means the script walked.
ALLOWED_CHOWN = {
    "chown -h librecrawl:librecrawl /app/data",
    "chown -h librecrawl:librecrawl /app/data/users.db",
    "chown -h librecrawl:librecrawl /app/data/users.db-wal",
    "chown -h librecrawl:librecrawl /app/data/users.db-shm",
    "chown -h librecrawl:librecrawl /app/data/users.db-journal",
    "chown -h librecrawl:librecrawl /app/data/archives",
}


def test_root_fixes_ownership_and_drops_privileges():
    proc, log = run(0, COMPOSE_CMD)
    assert proc.returncode == 0, proc.stderr
    assert log[0] == "mkdir -p /app/data", log
    gosu_at = log.index("gosu HOME=/home/librecrawl")
    chowns = log[1:gosu_at]
    assert chowns[0] == "chown -h librecrawl:librecrawl /app/data", chowns
    assert len(chowns) <= len(ALLOWED_CHOWN), chowns
    assert len(chowns) == len(set(chowns)), chowns
    assert set(chowns) <= ALLOWED_CHOWN, chowns
    assert not any(line.startswith("find ") for line in log), log
    assert log[gosu_at + 1:] == ["arg:librecrawl"] + ["arg:" + a for a in COMPOSE_CMD], log


def test_non_root_execs_directly():
    proc, log = run(1000, ["sh", "-c", 'printf "%s|" "$@"', "_", "a b", 'c"d'])
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == 'a b|c"d|', proc.stdout
    assert log == [], log


def test_errors_propagate():
    proc, _ = run(1000, ["sh", "-c", "exit 3"])
    assert proc.returncode == 3
    proc, log = run(0, COMPOSE_CMD, fail="chown")
    assert proc.returncode != 0
    assert not any(l.startswith("gosu") for l in log), log


if __name__ == "__main__":
    tests = [test_dockerfile, test_script_valid,
             test_root_fixes_ownership_and_drops_privileges,
             test_non_root_execs_directly, test_errors_propagate]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except Exception as e:
            failed += 1
            print(f"FAIL {t.__name__}: {e!r}")
    sys.exit(1 if failed else 0)
