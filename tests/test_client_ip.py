"""Guest quota uses the connection address, not a header the client can set.

    python tests/test_client_ip.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from main import app, get_client_ip  # noqa: E402

SPOOFED = {
    'CF-Connecting-IP': '198.51.100.77',
    'X-Forwarded-For': '198.51.100.78, 203.0.113.1',
    'X-Real-IP': '198.51.100.79',
}


def address(remote):
    # Set when the request starts. Assigning REMOTE_ADDR later leaves the cached address.
    environ = {} if remote is None else {'REMOTE_ADDR': remote}
    with app.test_request_context('/', headers=SPOOFED, environ_base=environ):
        return get_client_ip()


def check(remote, want):
    got = address(remote)
    if got != want:
        raise SystemExit(f'remote {remote!r} -> {got!r}, want {want!r}')


check('203.0.113.5', '203.0.113.5')
check('', 'unknown')
check(None, 'unknown')
print('ok')
