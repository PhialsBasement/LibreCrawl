"""Writes fetched responses into a gzipped WARC file, for replay in tools like ReplayWeb.page."""
import io
import os
import threading
from http.client import responses as HTTP_REASONS

from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

ARCHIVES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                            'data', 'archives')

def warc_path_for_crawl(crawl_id, archives_dir=None):
    """Where a saved crawl's archive lives."""
    return os.path.join(archives_dir or ARCHIVES_DIR, f'crawl-{int(crawl_id)}.warc.gz')


# Describe the stored body as-is: it is already decoded and not chunked
_DECODED_BODY_HEADERS = {'content-encoding', 'transfer-encoding', 'content-length'}


class WarcArchiver:
    """Appends records to one .warc.gz file, safe to call from several crawl threads.

    The file is opened per write, so a crawl that is stopped and resumed keeps
    appending to the same archive without any handle to manage.
    """

    def __init__(self, path, warcinfo=None):
        self.path = path
        self.warcinfo = warcinfo or {}
        self._lock = threading.Lock()
        self._claimed = set()

    def claim(self, url):
        """True the first time a URL is claimed, so shared assets are archived once per crawl."""
        with self._lock:
            if url in self._claimed:
                return False
            self._claimed.add(url)
            return True

    def write_response(self, url, status_code, headers, body, decoded=True):
        """Record one HTTP response.

        headers: (name, value) pairs as received.
        decoded: the body was already decompressed and de-chunked by the client,
        so the encoding headers no longer describe it and are replaced.
        """
        if not url or not isinstance(status_code, int):
            return
        body = body or b''
        header_list = [(str(name), str(value)) for name, value in (headers or [])]
        if decoded:
            header_list = [(n, v) for n, v in header_list if n.lower() not in _DECODED_BODY_HEADERS]
            header_list.append(('Content-Length', str(len(body))))

        status_line = f'{status_code} {HTTP_REASONS.get(status_code, "Unknown")}'
        http_headers = StatusAndHeaders(status_line, header_list, protocol='HTTP/1.1')

        with self._lock, self._open() as warc_file:
            writer = WARCWriter(warc_file, gzip=True)
            record = writer.create_warc_record(url, 'response', payload=io.BytesIO(body),
                                               length=len(body), http_headers=http_headers)
            writer.write_record(record)

    def write_requests_response(self, response, body):
        """Record a requests response, preceded by each redirect hop that led to it."""
        for hop in response.history:
            self.write_response(str(hop.url), hop.status_code, list(hop.raw.headers.items()), hop.content)
        self.write_response(str(response.url), response.status_code, list(response.raw.headers.items()), body)

    def _open(self):
        """Open for appending, writing the warcinfo record first when the file is new."""
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        is_new = not os.path.exists(self.path) or os.path.getsize(self.path) == 0
        warc_file = open(self.path, 'ab')
        if is_new:
            writer = WARCWriter(warc_file, gzip=True)
            writer.write_record(writer.create_warcinfo_record(os.path.basename(self.path), self.warcinfo))
        return warc_file
