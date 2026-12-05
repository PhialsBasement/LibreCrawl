"""Finds and archives the files a page needs to render: stylesheets, scripts, images and fonts."""
import re
import threading
from urllib.parse import urldefrag, urljoin, urlsplit

import requests

# Tag attributes that point at a single requisite
_URL_ATTRIBUTES = (
    ('script', 'src'), ('img', 'src'), ('source', 'src'), ('video', 'src'), ('video', 'poster'),
    ('audio', 'src'), ('track', 'src'), ('embed', 'src'), ('input', 'src'),
)
_SRCSET_TAGS = ('img', 'source')
_REQUISITE_LINK_RELS = {'stylesheet', 'icon', 'apple-touch-icon', 'preload', 'modulepreload', 'manifest'}

# url(...) with or without quotes, and @import "..."
_CSS_URL = re.compile(r'''url\(\s*(['"]?)(.*?)\1\s*\)|@import\s+(['"])(.*?)\3''', re.IGNORECASE)


def page_requisite_urls(soup, page_url):
    """Absolute URLs of the files a parsed HTML page needs, in page order, without duplicates."""
    found = []
    for link in soup.find_all('link', href=True):
        rels = {rel.lower() for rel in (link.get('rel') or [])}
        if rels & _REQUISITE_LINK_RELS:
            found.append(link['href'])
    for tag, attribute in _URL_ATTRIBUTES:
        found.extend(element[attribute] for element in soup.find_all(tag) if element.get(attribute))
    for tag in _SRCSET_TAGS:
        for element in soup.find_all(tag, srcset=True):
            found.extend(_srcset_urls(element['srcset']))
    for style in soup.find_all('style'):
        found.extend(_css_raw_urls(style.get_text()))
    for element in soup.find_all(style=True):
        found.extend(_css_raw_urls(element['style']))
    return _unique_absolute(found, page_url)


def css_requisite_urls(css_text, css_url):
    """Absolute URLs a stylesheet loads: fonts, background images and imported stylesheets."""
    return _unique_absolute(_css_raw_urls(css_text), css_url)


def _css_raw_urls(css_text):
    return [match.group(2) or match.group(4) for match in _CSS_URL.finditer(css_text or '')]


def _srcset_urls(srcset):
    """The URL part of each 'url 2x' or 'url 640w' candidate."""
    return [candidate.split()[0] for candidate in srcset.split(',') if candidate.strip()]


def _unique_absolute(raw_urls, base_url):
    seen, result = set(), []
    for raw in raw_urls:
        url = _absolute(raw, base_url)
        if url and url not in seen:
            seen.add(url)
            result.append(url)
    return result


def _absolute(raw, base_url):
    """Resolve against the page, dropping fragments; None for data:, javascript: and the like."""
    raw = (raw or '').strip()
    if not raw or raw.startswith('#'):
        return None
    url, _ = urldefrag(urljoin(base_url, raw))
    return url if url.startswith(('http://', 'https://')) else None


def _is_stylesheet(url, content_type):
    """By content type, or by extension for servers that send CSS as a generic type."""
    return 'css' in content_type or urlsplit(url).path.lower().endswith('.css')


class RequisiteArchiver:
    """Fetches each page requisite once per crawl and writes it to the web archive.

    fetch_allowed(url) decides robots.txt; wait_turn() applies the crawl delay.
    Stylesheets are followed one level, so their fonts and images are archived too.
    """

    def __init__(self, session, archiver, fetch_allowed, wait_turn, timeout, max_bytes=None):
        self.session = session
        self.archiver = archiver
        self.fetch_allowed = fetch_allowed
        self.wait_turn = wait_turn
        self.timeout = timeout
        self.max_bytes = max_bytes
        self._claimed = set()
        self._lock = threading.Lock()

    def archive_for_page(self, soup, page_url):
        for url in page_requisite_urls(soup, page_url):
            fetched = self._archive(url)
            if not fetched or not _is_stylesheet(url, fetched[0]):
                continue
            for nested_url in css_requisite_urls(fetched[1].decode('utf-8', 'replace'), url):
                self._archive(nested_url)

    def _claim(self, url):
        """True the first time a URL is seen in this crawl."""
        with self._lock:
            if url in self._claimed:
                return False
            self._claimed.add(url)
            return True

    def _archive(self, url):
        """Fetch and record one requisite; returns (content type, body) or None if skipped."""
        if not self._claim(url) or not self.fetch_allowed(url):
            return None
        self.wait_turn()
        try:
            with self.session.get(url, timeout=self.timeout, stream=True) as response:
                body = self._read_limited(response)
                if body is None:
                    return None
                self.archiver.write_requests_response(response, body)
                return response.headers.get('content-type', '').lower(), body
        except requests.RequestException:
            return None

    def _read_limited(self, response):
        """The decoded body, or None when it is larger than max_bytes."""
        if not self.max_bytes:
            return response.content
        body = response.raw.read(self.max_bytes + 1, decode_content=True)
        return None if len(body) > self.max_bytes else body
