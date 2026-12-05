"""
Main web crawler orchestrator with smooth rate limiting and modular architecture.
Refactored for better code practices and maintainability.
"""
import os
import requests
import socket
import ssl
import threading
import time
import asyncio
import re
from urllib.parse import urljoin, urlparse
from bs4 import BeautifulSoup
from concurrent.futures import ThreadPoolExecutor
from urllib.robotparser import RobotFileParser
import nest_asyncio

# Extensions treated as images by the "Crawl Images" setting
IMAGE_EXTENSIONS = {'jpg', 'jpeg', 'png', 'gif', 'webp', 'svg', 'ico', 'avif', 'bmp'}

# Parallel HEAD checks for images and (uncrawled) external links
HEAD_CHECK_WORKERS = 5


class _CrawlSession(requests.Session):
    """requests.Session that treats an unfollowable Location as the end of
    the redirect chain.

    requests parses the next hop even with allow_redirects=False (it fills
    response.next), so a Location such as "http://[bad/" or
    "javascript:alert(1)" raised and the 3xx response was lost: the URL was
    reported as a failed fetch. Stopping there keeps the 3xx as the result,
    which is what it is: a redirect nobody can follow. Network errors on a
    followable target and too-many-redirects still raise as before.
    """

    _UNFOLLOWABLE = (ValueError, requests.exceptions.InvalidURL,
                     requests.exceptions.InvalidSchema, requests.exceptions.MissingSchema)

    def resolve_redirects(self, resp, req, *args, **kwargs):
        generator = super().resolve_redirects(resp, req, *args, **kwargs)
        while True:
            try:
                yield next(generator)
            except StopIteration:
                return
            except self._UNFOLLOWABLE:
                return


def _header_text(value):
    """A response header as the server meant it. http.client decodes headers
    as latin-1, but non-ASCII header bytes are nearly always UTF-8 (requests
    applies the same repair to Location when it follows a redirect)."""
    if not value:
        return ''
    try:
        return value.encode('latin-1').decode('utf-8')
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value


def _header_canonicals(link_header):
    """URLs a Link response header declares canonical, e.g.
    Link: <https://example.com/page>; rel="canonical"."""
    if not link_header:
        return []
    try:
        # requests joins repeated headers with ", ", Playwright with "\n"
        links = requests.utils.parse_header_links(
            _header_text(link_header).replace('\n', ', '))
    except Exception:
        return []
    return [link['url'].strip() for link in links
            if link.get('url') and 'canonical' in str(link.get('rel', '')).lower().split()]


def _apply_header_canonicals(result, link_header):
    """Merge canonicals from the Link header into the row: they count
    towards multiple/conflicting canonicals, and stand in for the HTML
    tag when the page has none (PDFs can only declare one this way)."""
    urls = _header_canonicals(link_header)
    if not urls:
        return
    result['canonical_header'] = urls[0]
    result['canonicals'] = ((result.get('canonicals') or []) + urls)[:MAX_CANONICALS]
    result['canonical_count'] = (result.get('canonical_count') or 0) + len(urls)
    if not result.get('canonical_url'):
        result['canonical_url'] = urls[0]


def classify_fetch_error(exc_or_msg):
    """Classify a failed-fetch error into a coarse error_type.

    Accepts either an exception (walks the cause chain to handle
    requests/urllib3 wrappers) or a raw error string (from Playwright).
    Falls back to message inspection.

    Returns one of: 'dns_not_found', 'timeout', 'connection_refused',
    'ssl_error', 'redirect_loop', 'connection_error'.
    """
    if isinstance(exc_or_msg, BaseException):
        seen = set()
        cur = exc_or_msg
        while cur is not None and id(cur) not in seen:
            seen.add(id(cur))
            if isinstance(cur, requests.exceptions.TooManyRedirects):
                return 'redirect_loop'
            if isinstance(cur, socket.gaierror):
                return 'dns_not_found'
            if isinstance(cur, ssl.SSLError) or isinstance(cur, requests.exceptions.SSLError):
                return 'ssl_error'
            if isinstance(cur, ConnectionRefusedError):
                return 'connection_refused'
            if isinstance(cur, (socket.timeout, requests.exceptions.Timeout)):
                return 'timeout'
            cur = getattr(cur, '__cause__', None) or getattr(cur, '__context__', None)

    msg = str(exc_or_msg).lower()
    if 'too many redirects' in msg or 'err_too_many_redirects' in msg or 'exceeded 30 redirects' in msg:
        return 'redirect_loop'
    dns_markers = (
        'getaddrinfo failed',
        'name or service not known',
        'name resolution',
        'nodename nor servname',
        'no address associated',
        'name does not resolve',
        'temporary failure in name resolution',
        'name_not_resolved',
        'err_name_not_resolved',
        'nxdomain',
    )
    if any(m in msg for m in dns_markers):
        return 'dns_not_found'
    if 'timed out' in msg or 'timeout' in msg:
        return 'timeout'
    if 'refused' in msg or 'err_connection_refused' in msg:
        return 'connection_refused'
    if 'ssl' in msg or 'certificate' in msg or 'err_cert' in msg or 'tls' in msg:
        return 'ssl_error'
    return 'connection_error'

from src.core.rate_limiter import RateLimiter
from src.core.seo_extractor import SEOExtractor
from src.core.link_manager import LinkManager
from src.core.js_renderer import JavaScriptRenderer
from src.core.sitemap_parser import SitemapParser
from src.core.issue_detector import IssueDetector
from src.core.memory_monitor import MemoryMonitor
from src.core.memory_profiler import UserMemoryTracker
from src.core.event_log import CrawlEventLog
from src.core.custom_extractor import CustomExtractor
from src.core.warc_archiver import WarcArchiver, ARCHIVES_DIR, warc_path_for_crawl
from src.core.page_requisites import RequisiteArchiver
from src.core.crawl_analysis import CrawlAnalyzer, ANALYSIS_ISSUES, apply_indexability
from src.core.link_manager import normalize_url
from src.core.seo_extractor import MAX_CANONICALS

# Upper bound on URLs accepted for one list-mode crawl
MAX_LIST_URLS = 100000

# Issues produced once the crawl finishes; a resumed crawl recomputes them
RECOMPUTED_AT_FINISH = ANALYSIS_ISSUES | {'Duplicate Content Detected'}


class WebCrawler:
    """
    Main web crawler with smooth rate limiting and comprehensive SEO analysis.
    Uses modular architecture with separate components for different responsibilities.
    """

    def __init__(self, crawl_id=None, resume_from_db=False):
        # HTTP session
        self.session = _CrawlSession()
        self.session.headers.update({
            'User-Agent': 'LibreCrawl/1.0 (Web Crawler)'
        })
        self._set_pool_size(self._get_default_config()['concurrency'])

        # Base URL tracking
        self.base_url = None
        self.base_domain = None
        self.start_url = None  # the seed; never reported as an orphan

        # Component instances (initialized on demand)
        self.rate_limiter = None
        self.link_manager = None
        self.js_renderer = None
        self.warc_archiver = None
        self.requisite_archiver = None
        self.sitemap_parser = None
        self.issue_detector = None
        self.custom_extractor = None
        self.seo_extractor = SEOExtractor()
        self.memory_monitor = MemoryMonitor()
        self.user_memory = UserMemoryTracker()

        # Demo mode state
        self._demo_limit_reached = False

        # Sitemap discovery runs in a background thread; the crawl must not
        # declare "no more URLs" while it is still feeding the queue
        self._sitemap_discovery_done = True

        # Results storage
        self.crawl_results = []
        self.results_lock = threading.Lock()

        # Change journal for incremental UI sync
        self.event_log = CrawlEventLog()

        # State flags
        self.is_running = False
        self.is_paused = False
        self.is_running_pagespeed = False

        # Configuration
        self.config = self._get_default_config()

        # Statistics
        self.stats = {
            'discovered': 0,
            'crawled': 0,
            'depth': 0,
            'speed': 0.0,
            'start_time': None
        }

        # Pages actually fetched. stats['crawled'] also counts the rows
        # synthesized from HEAD checks, which are not fetches, so the
        # max_urls budget is measured with this instead: otherwise one
        # image-heavy page can exhaust the whole limit on its own.
        self.pages_crawled = 0

        # Thread reference
        self.crawl_thread = None

        # Robots.txt cache, with one lock per robots URL so parallel
        # workers on the same host fetch it once
        self._robots_cache = {}
        self._robots_locks = {}
        self._robots_locks_guard = threading.Lock()

        # Every URL listed in the site's XML sitemaps (normalised), for the
        # sitemap audit. Filled by background discovery; empty when no
        # sitemap was found or discovery is off.
        self.sitemap_urls = set()

        # HEAD status cache (avoids re-checking the same URL across pages)
        self._head_status_cache = {}
        # URLs already given a synthesized result row from a HEAD check
        self._synthesized_urls = set()

        # Database persistence
        self.crawl_id = crawl_id
        self.resume_mode = resume_from_db
        self.auto_save_interval = 30  # seconds
        self.batch_save_size = 50  # URLs before triggering save
        self.last_save_time = time.time()
        self.unsaved_urls = []
        self.unsaved_links = []
        self.unsaved_issues = []
        self._batch_lock = threading.Lock()
        self.auto_save_thread = None
        self.db_save_enabled = False  # Only enable when crawl_id is set

        # Enable nested asyncio for thread compatibility
        nest_asyncio.apply()

    def _set_pool_size(self, concurrency):
        """Size the urllib3 connection pool to the work actually in flight.

        requests defaults to 10 connections per host, but two things draw from
        the pool at once: the crawl workers, and the HEAD checks which run
        their own pool of HEAD_CHECK_WORKERS threads. Exceeding the limit makes
        urllib3 discard established connections ("Connection pool is full"),
        paying a fresh TCP and TLS handshake for the next request to that host.
        """
        size = max(10, int(concurrency) + HEAD_CHECK_WORKERS + 5)
        adapter = requests.adapters.HTTPAdapter(
            pool_connections=size, pool_maxsize=size, max_retries=0)
        self.session.mount('http://', adapter)
        self.session.mount('https://', adapter)

    def _get_default_config(self):
        """Get default configuration"""
        return {
            'max_depth': 3,
            'max_urls': 1000,
            'delay': 1.0,
            'follow_redirects': True,
            'crawl_external': False,
            'user_agent': 'LibreCrawl/1.0 (Web Crawler)',
            'timeout': 10,
            'retries': 3,
            'accept_language': 'en-US,en;q=0.9',
            'respect_robots': True,
            'allow_cookies': True,
            'include_extensions': ['html', 'htm', 'php', 'asp', 'aspx', 'jsp'],
            'crawl_images': False,
            'exclude_extensions': ['pdf', 'doc', 'docx', 'zip', 'exe', 'dmg'],
            'include_patterns': [],
            'exclude_patterns': [],
            'max_file_size': 50 * 1024 * 1024,
            'concurrency': 5,
            'memory_limit': 512 * 1024 * 1024,
            'log_level': 'INFO',
            'enable_proxy': False,
            'proxy_url': None,
            'custom_headers': {},
            'discover_sitemaps': True,
            'enable_pagespeed': False,
            'enable_javascript': False,
            'js_wait_time': 3,
            'js_timeout': 30,
            'js_browser': 'chromium',
            'js_headless': True,
            'js_user_agent': 'LibreCrawl/1.0 (Web Crawler with JavaScript)',
            'js_viewport_width': 1920,
            'js_viewport_height': 1080,
            'js_max_concurrent_pages': 3,
            'custom_extractors': [],
            'list_mode': False,
            'archive_warc': False,
            'issue_exclusion_patterns': [
                # WordPress admin & system paths
                '/wp-admin/*', '/wp-content/plugins/*', '/wp-content/themes/*', '/wp-content/uploads/*',
                '/wp-includes/*', '/wp-login.php', '/wp-cron.php', '/xmlrpc.php',
                '/wp-json/*', '/wp-activate.php', '/wp-signup.php', '/wp-trackback.php',

                # Auth & user management pages
                '/login*', '/signin*', '/sign-in*', '/log-in*', '/auth/*', '/authenticate/*',
                '/register*', '/signup*', '/sign-up*', '/registration/*',
                '/logout*', '/signout*', '/sign-out*', '/log-out*',
                '/forgot-password*', '/reset-password*', '/password-reset*', '/recover-password*',
                '/change-password*', '/account/password/*', '/user/password/*',
                '/activate/*', '/verification/*', '/verify/*', '/confirm/*',

                # Admin panels & dashboards
                '/admin/*', '/administrator/*', '/_admin/*', '/backend/*', '/dashboard/*',
                '/cpanel/*', '/phpmyadmin/*', '/pma/*', '/webmail/*', '/plesk/*',
                '/control-panel/*', '/manage/*', '/manager/*',

                # E-commerce checkout & cart
                '/checkout/*', '/cart/*', '/basket/*', '/payment/*', '/billing/*',
                '/order/*', '/orders/*', '/purchase/*',

                # User account pages
                '/account/*', '/profile/*', '/settings/*', '/preferences/*',
                '/my-account/*', '/user/*', '/member/*', '/members/*',

                # CGI & server scripts
                '/cgi-bin/*', '/cgi/*', '/fcgi-bin/*',

                # Version control & config
                '/.git/*', '/.svn/*', '/.hg/*', '/.bzr/*', '/.cvs/*',
                '/.env', '/.env.*', '/.htaccess', '/.htpasswd',
                '/web.config', '/app.config', '/composer.json', '/package.json',

                # Development & build artifacts
                '/node_modules/*', '/vendor/*', '/bower_components/*', '/jspm_packages/*',
                '/includes/*', '/lib/*', '/libs/*', '/src/*', '/dist/*', '/build/*', '/builds/*',
                '/_next/*', '/.next/*', '/out/*', '/_nuxt/*', '/.nuxt/*',

                # Testing & development
                '/test/*', '/tests/*', '/spec/*', '/specs/*', '/__tests__/*',
                '/debug/*', '/dev/*', '/development/*', '/staging/*',

                # API internal endpoints
                '/api/internal/*', '/api/admin/*', '/api/private/*',

                # System & internal
                '/private/*', '/system/*', '/core/*', '/internal/*',
                '/tmp/*', '/temp/*', '/cache/*', '/logs/*', '/log/*',
                '/backup/*', '/backups/*', '/old/*', '/archive/*', '/archives/*',
                '/config/*', '/configs/*', '/configuration/*',

                # Media upload forms
                '/upload/*', '/uploads/*', '/uploader/*', '/file-upload/*',

                # Search & filtering (often noisy for SEO)
                '/search*', '*/search/*', '?s=*', '?search=*',
                '*/filter/*', '?filter=*', '*/sort/*', '?sort=*',

                # Printer-friendly & special views
                '/print/*', '?print=*', '/preview/*', '?preview=*',
                '/embed/*', '?embed=*', '/amp/*', '/amp',

                # Feed URLs
                '/feed/*', '/feeds/*', '/rss/*', '*.rss', '/atom/*', '*.atom',

                # Common file types to exclude from issues
                '*.json', '*.xml', '*.yaml', '*.yml', '*.toml', '*.ini', '*.conf',
                '*.log', '*.txt', '*.csv', '*.sql', '*.db',
                '*.bak', '*.backup', '*.old', '*.orig', '*.tmp', '*.swp',
                '*.map', '*.min.js', '*.min.css'
            ]
        }

    @staticmethod
    def normalize_url_list(urls):
        """Clean a pasted URL list: add a scheme where missing, drop
        blanks and duplicates, keep the original order."""
        cleaned, seen = [], set()
        for raw in urls or []:
            u = str(raw).strip()
            if not u or u.startswith('#'):
                continue
            if not u.startswith(('http://', 'https://')):
                u = 'https://' + u
            if urlparse(u).netloc and u not in seen:
                seen.add(u)
                cleaned.append(u)
        return cleaned

    def start_crawl(self, url, user_id=None, session_id=None, url_list=None):
        """Start crawling from the given URL.

        With ``url_list`` the crawl runs in list mode: exactly those URLs
        are fetched and analysed, links are recorded but never followed,
        and sitemap discovery is skipped.
        """
        if self.is_running:
            return False, "Crawl already in progress"

        try:
            list_urls = None
            if url_list is not None:
                list_urls = self.normalize_url_list(url_list)
                if not list_urls:
                    return False, "The URL list has no valid URLs"
                if len(list_urls) > MAX_LIST_URLS:
                    return False, f"List mode accepts at most {MAX_LIST_URLS} URLs"
                url = list_urls[0]
            self.config['list_mode'] = list_urls is not None

            # Validate and normalize URL
            if not url.startswith(('http://', 'https://')):
                url = 'https://' + url

            parsed = urlparse(url)
            self.base_url = f"{parsed.scheme}://{parsed.netloc}"
            self.base_domain = parsed.netloc
            self.start_url = normalize_url(url)

            # Create database crawl record if session_id provided
            if session_id:
                from src.crawl_db import create_crawl
                self.crawl_id = create_crawl(
                    user_id=user_id,
                    session_id=session_id,
                    base_url=self.base_url,
                    base_domain=self.base_domain,
                    config_snapshot=self.config
                )
                if self.crawl_id:
                    self.db_save_enabled = True
                    print(f"Database persistence enabled for crawl {self.crawl_id}")

            # Initialize components
            self._initialize_components()

            # Reset state
            self._reset_state()

            # Seed the queue: the start URL, or the whole list
            for seed in (list_urls or [url]):
                self.link_manager.add_url(seed, 0)
            self.stats['discovered'] = self.link_manager.get_stats()['discovered']

            # Sitemaps are probed in the background so the crawl
            # starts at once; slow sites took seconds per probe.
            # List mode fetches only the list, so it skips them.
            if self.config.get('discover_sitemaps', True) and not list_urls:
                self._sitemap_discovery_done = False
                threading.Thread(target=self._discover_sitemaps_background,
                                 args=(url,), daemon=True).start()

            # Start auto-save thread if DB enabled
            if self.db_save_enabled:
                self._start_auto_save_thread()

            # Start crawling in separate thread
            self.is_running = True
            self.crawl_thread = threading.Thread(target=self._crawl_worker)
            self.crawl_thread.start()

            return True, "Crawl started successfully"

        except Exception as e:
            return False, f"Error starting crawl: {str(e)}"

    def _initialize_components(self):
        """Initialize all crawler components"""
        # Calculate requests per second from delay
        if self.config['delay'] > 0:
            requests_per_second = 1.0 / self.config['delay']
        else:
            # If delay is 0, set high rate but still smooth
            requests_per_second = 100.0

        self.rate_limiter = RateLimiter(requests_per_second)
        self.link_manager = LinkManager(self.base_domain, event_log=self.event_log)
        self.sitemap_parser = SitemapParser(self.session, self.base_domain, self.config['timeout'])
        self.issue_detector = IssueDetector(self.config.get('issue_exclusion_patterns', []))
        extractor = CustomExtractor(self.config.get('custom_extractors') or [])
        for error in extractor.errors:
            print(f"Custom extraction rule skipped: {error}")
        self.custom_extractor = extractor if extractor else None

        # Initialize JS renderer if needed
        if self.config.get('enable_javascript', False):
            self.js_renderer = JavaScriptRenderer(self.config)

        self.warc_archiver = None
        self.requisite_archiver = None
        if self.config.get('archive_warc'):
            self.warc_archiver = self._create_warc_archiver()
            self.requisite_archiver = RequisiteArchiver(
                self.session, self.warc_archiver,
                fetch_allowed=lambda url: not self.config.get('respect_robots', True) or self._check_robots_txt(url),
                wait_turn=self.rate_limiter.acquire,
                timeout=self.config['timeout'],
                max_bytes=self.config.get('max_file_size') or None,
            )
        if self.js_renderer:
            self.js_renderer.archiver = self.warc_archiver

    def _create_warc_archiver(self):
        """One archive per crawl, named after its database id when it has one."""
        if self.crawl_id:
            path = warc_path_for_crawl(self.crawl_id, ARCHIVES_DIR)
        else:
            path = os.path.join(ARCHIVES_DIR, f'crawl-unsaved-{int(time.time())}.warc.gz')
        return WarcArchiver(path, warcinfo={
            'software': 'LibreCrawl',
            'format': 'WARC File Format 1.1',
            'isPartOf': self.start_url or self.base_url or '',
        })

    def _archive_requests_response(self, response):
        """Write a requests response, and each redirect hop before it, to the archive."""
        if not self.warc_archiver:
            return
        try:
            self.warc_archiver.write_requests_response(response, response.content)
        except Exception as e:
            self._stop_archiving(e)

    def _archive_page_requisites(self, soup, page_url):
        """Archive the stylesheets, scripts, images and fonts the page needs to render."""
        if not self.warc_archiver:
            return
        try:
            self.requisite_archiver.archive_for_page(soup, page_url)
        except OSError as e:
            self._stop_archiving(e)

    def _stop_archiving(self, error):
        print(f"Web archive disabled for this crawl, writing failed: {error}")
        self.warc_archiver = None

    def _reset_state(self):
        """Reset crawler state"""
        if self.link_manager:
            self.link_manager.reset()
        if self.issue_detector:
            self.issue_detector.reset()

        self.crawl_results.clear()
        self.pages_crawled = 0
        self.event_log.new_epoch()
        self._head_status_cache.clear()
        self._synthesized_urls.clear()
        self.sitemap_urls = set()
        self.stats = {
            'discovered': 0,
            'crawled': 0,
            'depth': 0,
            'speed': 0.0,
            'start_time': time.time()
        }

        # Start memory monitoring
        self.memory_monitor.start_monitoring()
        self.user_memory.reset()
        self._demo_limit_reached = False
        self._sitemap_discovery_done = True

    def _discover_sitemaps_background(self, base_url):
        """Run sitemap discovery off the request thread; the completion
        checks in the crawl workers wait on _sitemap_discovery_done"""
        try:
            print(f"Starting sitemap discovery for {base_url}")
            self._discover_and_add_sitemap_urls(base_url)
            print(f"Sitemap discovery completed. Total discovered URLs: {self.stats['discovered']}")
        except Exception as e:
            print(f"Sitemap discovery error: {e}")
        finally:
            self._sitemap_discovery_done = True

    def _discover_and_add_sitemap_urls(self, base_url):
        """Discover sitemaps and add URLs to crawl queue"""
        sitemap_urls = self.sitemap_parser.discover_sitemaps(base_url)

        # Keep the full list (filtered URLs included) for the sitemap audit
        listed = set()
        for url in sitemap_urls:
            try:
                url = normalize_url(url.strip())
            except ValueError:
                continue
            if url.startswith(('http://', 'https://')):
                listed.add(url)
        self.sitemap_urls = listed

        added_count = 0
        filtered_count = 0

        for url in sitemap_urls:
            # One malformed <loc> must not stop the rest being queued
            try:
                allowed = self._should_crawl_url(url)
                if allowed:
                    self.link_manager.add_url(url, 0)
            except ValueError:
                allowed = False
            if allowed:
                added_count += 1
            else:
                filtered_count += 1

        self.stats['discovered'] = self.link_manager.get_stats()['discovered']
        print(f"Sitemap processing: {added_count} added, {filtered_count} filtered")

    def stop_crawl(self):
        """Stop the current crawl"""
        self.is_running = False
        self.is_paused = False
        self.is_running_pagespeed = False

        if self.crawl_thread and self.crawl_thread.is_alive():
            self.crawl_thread.join(timeout=5)

        # Save final data to database
        if self.db_save_enabled and self.crawl_id:
            self._save_batch_to_db(force=True)
            from src.crawl_db import get_crawl_by_id, set_crawl_status
            crawl = get_crawl_by_id(self.crawl_id)
            # Don't overwrite 'completed' status (e.g. from cleanup thread)
            if crawl and crawl['status'] != 'completed':
                set_crawl_status(self.crawl_id, 'stopped')

        # Clean up JavaScript resources if enabled
        if self.js_renderer:
            asyncio.run(self.js_renderer.cleanup())
            self.js_renderer = None

        return True, "Crawl and PageSpeed analysis stopped"

    def pause_crawl(self):
        """Pause the current crawl"""
        if not self.is_running:
            return False, "No crawl in progress"
        self.is_paused = True

        # Save checkpoint when pausing
        if self.db_save_enabled and self.crawl_id:
            self._save_batch_to_db(force=True)
            self._save_queue_checkpoint()
            from src.crawl_db import set_crawl_status
            set_crawl_status(self.crawl_id, 'paused')

        return True, "Crawl paused"

    def resume_crawl(self):
        """Resume the paused crawl"""
        if not self.is_running:
            return False, "No crawl in progress"
        if not self.is_paused:
            return False, "Crawl is not paused"
        self.is_paused = False

        # Update status in database
        if self.db_save_enabled and self.crawl_id:
            from src.crawl_db import set_crawl_status
            set_crawl_status(self.crawl_id, 'running')

        return True, "Crawl resumed"

    def resume_from_database(self, crawl_id, user_id=None, session_id=None):
        """Resume a previously interrupted crawl from database"""
        if self.is_running:
            return False, "Crawl already in progress"

        try:
            from src.crawl_db import get_resume_data, load_crawled_urls, set_crawl_status
            from collections import deque

            # Load crawl data
            crawl_data = get_resume_data(crawl_id)

            if not crawl_data:
                return False, "Cannot resume this crawl - not found"

            if crawl_data['status'] not in ['paused', 'failed', 'running', 'stopped']:
                return False, f"Cannot resume crawl with status: {crawl_data['status']}"

            # Verify user owns this crawl (if not guest)
            if user_id and crawl_data.get('user_id') != user_id:
                return False, "Unauthorized - you don't own this crawl"

            # Restore basic state
            self.crawl_id = crawl_id
            self.base_url = crawl_data['base_url']
            self.base_domain = crawl_data['base_domain']
            self.start_url = normalize_url(self.base_url)
            # Preserve demo keys across config restore
            demo_mode = self.config.get('demo_mode', False)
            demo_limit = self.config.get('demo_memory_limit_bytes', 0)
            self.config = crawl_data.get('config_snapshot', self._get_default_config())
            if demo_mode:
                self.config['demo_mode'] = True
                self.config['demo_memory_limit_bytes'] = demo_limit
            self.db_save_enabled = True

            # Initialize components
            self._initialize_components()

            # Load already crawled URLs from database
            from src.crawl_db import load_crawl_links, load_crawl_issues

            print(f"Loading crawled data from database...")
            self.crawl_results = load_crawled_urls(crawl_id)

            # Mark all crawled URLs as discovered to prevent re-discovery
            for url_data in self.crawl_results:
                url = url_data.get('url')
                if url:
                    self.link_manager.all_discovered_urls.add(url)

            # Load links and restore to link manager
            loaded_links = load_crawl_links(crawl_id)
            if loaded_links:
                self.link_manager.all_links = loaded_links
                # Rebuild links_set for duplicate detection
                for link in loaded_links:
                    link_key = f"{link['source_url']}|{link['target_url']}"
                    self.link_manager.links_set.add(link_key)

            # Load issues and restore to issue detector. Issues computed at
            # the end of a crawl (site-wide analysis, duplicate content) are
            # recomputed when the resumed crawl finishes, so the ones from
            # the earlier run are dropped rather than saved a second time.
            loaded_issues = load_crawl_issues(crawl_id)
            recomputed = RECOMPUTED_AT_FINISH
            if any(i.get('issue') in recomputed for i in loaded_issues):
                from src.crawl_db import delete_issues_by_name
                delete_issues_by_name(crawl_id, recomputed)
                loaded_issues = [i for i in loaded_issues if i.get('issue') not in recomputed]
            if loaded_issues:
                self.issue_detector.detected_issues = loaded_issues

            print(f"Loaded {len(self.crawl_results)} URLs, {len(loaded_links)} links, {len(loaded_issues)} issues from database")

            # Account for loaded data in per-user memory tracker
            self.user_memory.reset()
            self._demo_limit_reached = False
            for url_data in self.crawl_results:
                self.user_memory.track_url(url_data)
            if loaded_links:
                self.user_memory.track_links(loaded_links)
            if loaded_issues:
                self.user_memory.track_issues(loaded_issues)
            print(f"User memory tracker: {self.user_memory.total_mb:.0f}MB from loaded data")

            # Rebuild the event log so polling clients resync the loaded data
            self.event_log.new_epoch()
            self.event_log.emit_many('url', [self._client_url_data(u) for u in self.crawl_results])
            self.event_log.emit_many('link', loaded_links)
            self.event_log.emit_many('issue', loaded_issues)

            # Restore statistics. Resumed rows count against max_urls so a
            # resume cannot push the crawl past the configured limit.
            self.stats['crawled'] = len(self.crawl_results)
            self.pages_crawled = len(self.crawl_results)
            self.stats['discovered'] = crawl_data.get('urls_discovered', 0)
            self.stats['depth'] = crawl_data.get('max_depth_reached', 0)
            self.stats['start_time'] = time.time()  # New start time for resume

            # Restore queue state from checkpoint
            checkpoint = crawl_data.get('resume_checkpoint', {})
            if checkpoint:
                # Restore discovered URLs queue
                if 'discovered_urls' in checkpoint:
                    discovered_list = checkpoint['discovered_urls']
                    self.link_manager.discovered_urls = deque(discovered_list)

                # Restore visited URLs set
                if 'visited_urls' in checkpoint:
                    self.link_manager.visited_urls = set(checkpoint['visited_urls'])

                print(f"Restored queue: {len(self.link_manager.discovered_urls)} pending, "
                      f"{len(self.link_manager.visited_urls)} visited")

            # If queue is empty (no checkpoint or crawl crashed early),
            # rebuild it from links. List mode never follows links.
            queue_empty = len(self.link_manager.discovered_urls) == 0
            spider_mode = not self.config.get('list_mode')
            if queue_empty and spider_mode:
                print("Queue is empty - rebuilding from discovered links")

                # Get all URLs from loaded links that haven't been crawled yet
                crawled_urls = set(url_data.get('url') for url_data in self.crawl_results)

                # Add any linked URLs that haven't been crawled yet
                added_count = 0
                for link in loaded_links:
                    target_url = link.get('target_url')
                    if target_url and target_url not in crawled_urls and link.get('is_internal'):
                        self.link_manager.add_url(target_url, link.get('depth', 1))
                        added_count += 1

                print(f"Added {added_count} pending URLs to queue from links")

                # If still empty, crawl is complete
                if not self.link_manager.discovered_urls:
                    print("No pending URLs found - crawl was already complete")

                self.stats['discovered'] = len(self.link_manager.all_discovered_urls)

            # Re-read the sitemaps for the sitemap audit (and to queue any
            # listed URL the interrupted run never reached)
            self.sitemap_urls = set()
            if self.config.get('discover_sitemaps', True) and not self.config.get('list_mode'):
                self._sitemap_discovery_done = False
                threading.Thread(target=self._discover_sitemaps_background,
                                 args=(self.base_url,), daemon=True).start()

            # Update status to running
            set_crawl_status(crawl_id, 'running')

            # Start auto-save thread
            self._start_auto_save_thread()

            # Start crawling
            self.is_running = True
            self.crawl_thread = threading.Thread(target=self._crawl_worker)
            self.crawl_thread.start()

            return True, f"Resumed crawl from {self.stats['crawled']} URLs"

        except Exception as e:
            print(f"Error resuming crawl: {e}")
            import traceback
            traceback.print_exc()
            return False, f"Error resuming crawl: {str(e)}"

    def load_data(self, crawl, urls, links, issues):
        """Inject a historical crawl's data into this instance for viewing/export.

        Rebuilds the event log under a new epoch, so any polling client
        drops its accumulated state and replays the loaded data.
        """
        self.crawl_id = crawl.get('id')
        self.base_url = crawl['base_url']
        self.base_domain = crawl['base_domain']

        # A freshly created instance has no components yet (they normally
        # initialize on start_crawl) — without them, loaded links/issues
        # would silently vanish
        if not self.link_manager or not self.issue_detector:
            self._initialize_components()

        with self.results_lock:
            self.crawl_results = urls
        self.stats['crawled'] = len(urls)
        self.stats['discovered'] = len(urls)
        self.pages_crawled = len(urls)

        self.link_manager.all_links = links
        self.link_manager.links_set.clear()
        for link in links:
            self.link_manager.links_set.add(f"{link['source_url']}|{link['target_url']}")

        self.issue_detector.detected_issues = issues

        # Rebuild per-user memory tracker for loaded data
        self.user_memory.reset()
        self._demo_limit_reached = False
        for url_data in urls:
            self.user_memory.track_url(url_data)
        if links:
            self.user_memory.track_links(links)
        if issues:
            self.user_memory.track_issues(issues)

        self.event_log.new_epoch()
        self.event_log.emit_many('url', [self._client_url_data(u) for u in urls])
        self.event_log.emit_many('link', links)
        self.event_log.emit_many('issue', issues)

    def get_status_light(self):
        """Current status, stats and progress — without the data arrays.
        Data reaches polling clients through the event log instead."""
        if self._demo_limit_reached and not self.is_running:
            status = 'demo_stopped'
        elif not self.is_running and self.stats['crawled'] > 0:
            status = 'completed'
        elif not self.is_running and self.stats['crawled'] == 0:
            status = 'idle'
        else:
            status = 'running'

        # Calculate speed
        if self.stats['start_time']:
            elapsed = time.time() - self.stats['start_time']
            self.stats['speed'] = round(self.stats['crawled'] / max(elapsed, 1), 2)

        # Get link manager stats
        link_stats = self.link_manager.get_stats() if self.link_manager else {'discovered': 0}

        # Backfill link target statuses from crawled URLs. The link manager
        # journals the ones that changed itself, under its own lock.
        if self.link_manager:
            self.link_manager.update_link_statuses(self.crawl_results)

        # Update memory stats
        self.memory_monitor.update()

        # Per-user data sizes from incremental tracker (O(1), no recursion)
        data_sizes = self.user_memory.get_stats()

        return {
            'status': status,
            'stats': {
                **self.stats,
                'discovered': link_stats['discovered']
            },
            'progress': min(100, (self.stats['crawled'] / max(link_stats['discovered'], 1)) * 100),
            'is_running_pagespeed': self.is_running_pagespeed,
            'memory': self.memory_monitor.get_stats(),
            'memory_data': data_sizes,
            'demo_stopped': self._demo_limit_reached,
            'demo_mode': self.config.get('demo_mode', False),
            'crawl_id': self.crawl_id
        }

    def get_status(self):
        """Full status snapshot including data arrays (initial load, save, export)"""
        status_data = self.get_status_light()
        status_data['urls'] = [self._client_url_data(u) for u in self.crawl_results]
        status_data['links'] = self.link_manager.all_links.copy() if self.link_manager else []
        status_data['issues'] = self.issue_detector.get_issues() if self.issue_detector else []
        return status_data

    def _client_url_data(self, data):
        """Strip crawl-only text fields before sending a URL row to the UI."""
        return {k: v for k, v in data.items() if k not in ('body_text', 'heading_texts')}

    def _save_batch_to_db(self, force=False):
        """Save batched data to database"""
        if not self.db_save_enabled or not self.crawl_id:
            return

        from src.crawl_db import save_url_batch, save_links_batch, save_issues_batch, update_crawl_stats

        # Take the pending batches before touching the database. Crawl workers
        # keep appending during the write and the auto-save thread can run this
        # concurrently with the worker, so clearing the lists after the write
        # silently dropped everything appended in between. Each list keeps its
        # identity and only the rows actually taken are removed, so appends that
        # land mid-write survive and go out with the next batch.
        def take(batch):
            with self._batch_lock:
                taken = batch[:]
                del batch[:len(taken)]
            return taken

        urls = take(self.unsaved_urls)
        links = take(self.unsaved_links)
        issues = take(self.unsaved_issues)

        try:
            if urls:
                save_url_batch(self.crawl_id, urls)

            if links:
                save_links_batch(self.crawl_id, links)

            if issues:
                save_issues_batch(self.crawl_id, issues)

            # Update statistics
            memory_stats = self.memory_monitor.get_stats()
            update_crawl_stats(
                self.crawl_id,
                discovered=self.stats['discovered'],
                crawled=self.stats['crawled'],
                max_depth=self.stats['depth'],
                peak_memory_mb=memory_stats.get('peak_mb', 0),
                estimated_size_mb=memory_stats.get('estimated_crawl_mb', 0)
            )

            self.last_save_time = time.time()
            print(f"Saved batch to database for crawl {self.crawl_id}")

        except Exception as e:
            print(f"Error saving batch to database: {e}")
            import traceback
            traceback.print_exc()

    def _save_queue_checkpoint(self):
        """Save current queue state for crash recovery"""
        if not self.db_save_enabled or not self.crawl_id or not self.link_manager:
            return

        from src.crawl_db import save_checkpoint

        try:
            # Get discovered URLs from link manager
            # Spider mode caps the checkpoint (links rebuild the
            # rest). A list cannot be rebuilt, so keep all of it.
            discovered_urls = []
            if hasattr(self.link_manager, 'discovered_urls'):
                discovered_urls = list(self.link_manager.discovered_urls)
                if not self.config.get('list_mode'):
                    discovered_urls = discovered_urls[:1000]

            # Get visited URLs
            visited_urls = []
            if hasattr(self.link_manager, 'visited_urls'):
                visited_urls = list(self.link_manager.visited_urls)

            checkpoint = {
                'discovered_urls': discovered_urls,
                'visited_urls': visited_urls,
                'pending_count': self.link_manager.get_stats().get('pending', 0)
            }

            save_checkpoint(self.crawl_id, checkpoint)
            print(f"Saved queue checkpoint for crawl {self.crawl_id}")

        except Exception as e:
            print(f"Error saving checkpoint: {e}")

    def _start_auto_save_thread(self):
        """Background thread for periodic saves"""
        def auto_save_worker():
            while self.is_running:
                time.sleep(5)  # Check every 5 seconds
                if time.time() - self.last_save_time >= self.auto_save_interval:
                    self._save_batch_to_db()
                    self._save_queue_checkpoint()

        self.auto_save_thread = threading.Thread(target=auto_save_worker, daemon=True)
        self.auto_save_thread.start()
        print("Auto-save thread started")

    def update_config(self, new_config):
        """Update crawler configuration"""
        self.config.update(new_config)

        # Update session headers
        self.session.headers.update({
            'User-Agent': self.config['user_agent'],
            'Accept-Language': self.config['accept_language']
        })

        # Add custom headers
        if self.config['custom_headers']:
            self.session.headers.update(self.config['custom_headers'])

        # Configure proxy if enabled
        if self.config['enable_proxy'] and self.config['proxy_url']:
            self.session.proxies = {
                'http': self.config['proxy_url'],
                'https': self.config['proxy_url']
            }
        else:
            self.session.proxies = {}

        # Keep the connection pool in step with the configured concurrency
        self._set_pool_size(self.config.get('concurrency', 5))

        # Update rate limiter if it exists
        if self.rate_limiter:
            if self.config['delay'] > 0:
                self.rate_limiter.update_rate(1.0 / self.config['delay'])
            else:
                self.rate_limiter.update_rate(100.0)

    def _crawl_worker(self):
        """Main crawling worker with smooth rate limiting"""
        # Use async approach if JavaScript rendering is enabled
        if self.config.get('enable_javascript', False):
            print("Initializing JavaScript rendering...")
            asyncio.run(self._crawl_async_with_js())
            return

        # Traditional HTTP crawling with smooth rate limiting
        max_workers = self.config.get('concurrency', 5)

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            active_futures = {}

            while self.is_running:
                try:
                    # Check if paused
                    if self.is_paused:
                        time.sleep(1)
                        continue

                    # Submit new tasks - fill ALL available slots, apply rate limiting per task
                    while (len(active_futures) < max_workers and
                           self.pages_crawled < self.config['max_urls']):

                        url_info = self.link_manager.get_next_url()
                        if not url_info:
                            break

                        current_url, depth = url_info

                        # Skip if depth exceeded
                        if depth > self.config['max_depth']:
                            continue

                        # Rate limiting happens in _crawl_url_with_requests
                        print(f"Submitting task for: {current_url}")
                        future = executor.submit(self._crawl_url, current_url, depth)
                        active_futures[future] = current_url

                    # Process completed tasks
                    completed_futures = []
                    for future in list(active_futures.keys()):
                        if future.done():
                            completed_futures.append(future)
                            try:
                                result = future.result()
                                if result:
                                    self._finalize_result(result)
                                    with self.results_lock:
                                        self.crawl_results.append(result)
                                        self.stats['crawled'] += 1
                                        self.pages_crawled += 1
                                        self.stats['depth'] = max(self.stats['depth'], result.get('depth', 0))
                                        print(f"Added URL to results: {result['url']} - Total in results: {len(self.crawl_results)}")
                                        self.event_log.emit('url', self._client_url_data(result))
                                        if self.db_save_enabled:
                                            self.unsaved_urls.append(result)

                                    # Track per-user memory
                                    self.user_memory.track_url(result)

                                    # Detect issues
                                    issues_before = len(self.issue_detector.detected_issues)
                                    self.issue_detector.detect_issues(result)
                                    issues_after = len(self.issue_detector.detected_issues)

                                    # Track + batch new issues
                                    if issues_after > issues_before:
                                        new_issues = self.issue_detector.detected_issues[issues_before:issues_after]
                                        self.event_log.emit_many('issue', new_issues)
                                        self.user_memory.track_issues(new_issues)
                                        if self.db_save_enabled:
                                            self.unsaved_issues.extend(new_issues)

                                    if (self.db_save_enabled and
                                            len(self.unsaved_urls) >= self.batch_save_size):
                                        self._save_batch_to_db()
                            except Exception as e:
                                print(f"Error in crawl task: {e}")

                    # Remove completed futures
                    for future in completed_futures:
                        del active_futures[future]

                    # Demo mode: check per-user memory limit
                    if self.config.get('demo_mode') and self.user_memory.total_bytes >= self.config.get('demo_memory_limit_bytes', 0):
                        print(f"DEMO MODE: Per-user memory limit reached ({self.user_memory.total_mb:.0f}MB)")
                        self._demo_limit_reached = True
                        break

                    # Check for completion
                    if self.pages_crawled >= self.config['max_urls']:
                        print(f"Reached maximum URLs limit ({self.config['max_urls']})")
                        break

                    # Check if no more work (sitemap discovery may still be
                    # feeding the queue in the background — don't quit early)
                    link_stats = self.link_manager.get_stats()
                    if link_stats['pending'] == 0 and len(active_futures) == 0:
                        if not self._sitemap_discovery_done:
                            time.sleep(0.2)
                            continue
                        print("No more URLs to crawl")
                        break

                    # Tiny sleep only to yield CPU
                    time.sleep(0.001)

                except Exception as e:
                    print(f"Error in crawl worker: {e}")
                    time.sleep(1)

        # Skip post-processing if demo limit was hit — no further memory use
        if not self._demo_limit_reached:
            # Run PageSpeed analysis if enabled
            if self.config.get('enable_pagespeed', False):
                print("Running PageSpeed analysis...")
                self.is_running_pagespeed = True
                self._run_pagespeed_analysis()
                self.is_running_pagespeed = False

            # Update all linked_from fields before completing
            self._update_all_linked_from()

            # Run duplication detection on all crawled content
            if self.issue_detector and self.config.get('enable_duplication_check', True):
                print("Running duplication detection...")
                duplication_threshold = self.config.get('duplication_threshold', 0.85)
                self._detect_duplication_issues(duplication_threshold)
                print(f"Duplication detection complete. Total issues: {len(self.issue_detector.get_issues())}")

            self._run_crawl_analysis()

        # Save final data and set appropriate status
        if self.db_save_enabled and self.crawl_id:
            self._save_batch_to_db(force=True)
            if not self._demo_limit_reached:
                self._persist_analysis()
            from src.crawl_db import set_crawl_status
            if self._demo_limit_reached:
                set_crawl_status(self.crawl_id, 'demo_stopped')
            else:
                set_crawl_status(self.crawl_id, 'completed')

        # Mark crawl as complete
        self.is_running = False
        if self._demo_limit_reached:
            print(f"Crawl stopped (demo limit). User memory: {self.user_memory.total_mb:.0f}MB. Crawled: {self.stats['crawled']}")
        else:
            print(f"Crawl completed. Discovered: {self.stats['discovered']}, Crawled: {self.stats['crawled']}")

    def _crawl_url(self, url, depth):
        """Crawl a single URL"""
        # Use JavaScript rendering if enabled
        if self.config.get('enable_javascript', False):
            return asyncio.run(self._crawl_url_with_javascript(url, depth))
        else:
            return self._crawl_url_with_requests(url, depth)

    def _robots_blocked_result(self, url, depth):
        """In list mode, a row for a listed URL robots.txt disallows.

        Spider mode filters these before queueing, but a list is seeded
        directly, so the check happens at fetch time and the URL still
        gets a row saying why it was skipped.
        """
        if self.config.get('list_mode') and self.config.get('respect_robots', True):
            if self._check_robots_txt(url):
                return None
            result = self.seo_extractor.create_empty_result(
                url, depth, 0, 'Blocked by robots.txt', error_type='blocked_by_robots')
            result['is_internal'] = self.link_manager.is_internal(url)
            return result
        return None

    def _apply_custom_extraction(self, soup, raw_html, result):
        if self.custom_extractor:
            result['custom_extraction'] = self.custom_extractor.extract(soup, raw_html)

    def _should_follow_links(self, depth, content_is_internal):
        """Whether a fetched page may seed the queue.

        Gated on where the content lives: a page that redirected
        off-domain is external content.
        """
        if self.config.get('list_mode') or depth >= self.config['max_depth']:
            return False
        return content_is_internal or self.config['crawl_external']

    def _crawl_url_with_requests(self, url, depth):
        """Crawl a single URL using traditional HTTP requests"""
        blocked = self._robots_blocked_result(url, depth)
        if blocked:
            return blocked

        print(f"Starting crawl of {url}")
        retries = self.config.get('retries', 3)

        # Space out page fetches by the configured delay, as the
        # JavaScript path does in its submit loop
        if self.config.get('delay', 0) > 0:
            self.rate_limiter.acquire()
        start_time = time.time()

        try:
            # Check file size if configured
            if self.config.get('max_file_size', 0) > 0:
                try:
                    head_response = self.session.head(
                        url,
                        timeout=self.config['timeout'],
                        allow_redirects=self.config['follow_redirects']
                    )
                    content_length = head_response.headers.get('content-length')
                    if content_length and int(content_length) > self.config['max_file_size']:
                        return self.seo_extractor.create_empty_result(
                            url, depth, 0,
                            f'File too large: {content_length} bytes',
                            error_type='file_too_large'
                        )
                except:
                    pass  # Continue if HEAD request fails

            # Fetch the page with retries
            response = None
            for attempt in range(retries + 1):
                try:
                    response = self.session.get(
                        url,
                        timeout=self.config['timeout'],
                        allow_redirects=self.config['follow_redirects']
                    )
                    break
                except Exception as e:
                    if attempt >= retries:
                        raise e
                    time.sleep(1)

            self._archive_requests_response(response)

            # Determine if URL is internal
            is_internal = self.link_manager.is_internal(url)

            # Where the content actually lives after any redirects — relative
            # links in the HTML must resolve against this, not the requested
            # URL (a redirect to another site would otherwise spray that
            # site's relative links across our own domain)
            final_url = str(response.url) if response.url else url
            content_is_internal = self.link_manager.is_internal(final_url)

            # Create result structure
            result = {
                'url': url,
                'status_code': response.status_code,
                'error_type': None,
                'content_type': response.headers.get('content-type', '').split(';')[0],
                'size': len(response.content),
                'is_internal': is_internal,
                'depth': depth,
                'title': '',
                'meta_description': '',
                'h1': '',
                'h2': [],
                'h3': [],
                'word_count': 0,
                'body_text': '',
                'heading_texts': [],
                'meta_tags': {},
                'og_tags': {},
                'twitter_tags': {},
                'canonical_url': '',
                'lang': '',
                'charset': '',
                'viewport': '',
                'robots': '',
                'author': '',
                'keywords': '',
                'generator': '',
                'theme_color': '',
                'json_ld': [],
                'analytics': {
                    'google_analytics': False,
                    'gtag': False,
                    'ga4_id': '',
                    'gtm_id': '',
                    'facebook_pixel': False,
                    'hotjar': False,
                    'mixpanel': False
                },
                'images': [],
                'external_links': 0,
                'internal_links': 0,
                'response_time': 0,
                'redirects': [],
                'hreflang': [],
                'schema_org': [],
                'linked_from': []
            }

            # Record the redirect chain (previously always left empty)
            if response.history:
                result['redirects'] = [
                    {'url': str(h.url), 'status_code': h.status_code} for h in response.history
                ]
                result['redirected_to'] = final_url

            # Indexing directives can arrive as a header instead of a meta
            # tag (requests joins repeated headers with ", ")
            result['x_robots_tag'] = _header_text(response.headers.get('X-Robots-Tag', ''))

            # With redirects not followed, keep the hop so chains and loops
            # can be traced through the crawled rows afterwards. A malformed
            # Location must not turn a fetched page into an error row.
            if 300 <= response.status_code < 400 and response.headers.get('Location'):
                try:
                    result['redirect_target'] = urljoin(
                        url, _header_text(response.headers['Location']))
                except ValueError:
                    result['redirect_target'] = _header_text(response.headers['Location'])

            # Only parse HTML content
            if 'text/html' in response.headers.get('content-type', ''):
                soup = BeautifulSoup(response.content, 'html.parser')
                # An off-site redirect target is archived, but not its whole asset tree
                if content_is_internal:
                    self._archive_page_requisites(soup, final_url)

                # Extract comprehensive data using SEO extractor
                self.seo_extractor.extract_basic_seo_data(soup, result)
                self.seo_extractor.extract_meta_tags(soup, result)
                self.seo_extractor.extract_opengraph_tags(soup, result)
                self.seo_extractor.extract_twitter_tags(soup, result)
                self.seo_extractor.extract_json_ld(soup, result)
                self.seo_extractor.extract_analytics_tracking(soup, response.text, result)
                self.seo_extractor.extract_images(soup, final_url, result)
                self.seo_extractor.extract_link_counts(soup, result, self.base_domain)
                self.seo_extractor.extract_hreflang(soup, result)
                self.seo_extractor.extract_schema_org(soup, result)
                self._apply_custom_extraction(soup, response.content, result)

                # Collect all links (returns only the ones new to this crawl)
                new_links = self.link_manager.collect_all_links(soup, url, self.crawl_results,
                                                                base_url=final_url)

                # Track + batch new links
                if new_links:
                    self._head_check_new_links(new_links, result, depth + 1)

                    # (link events were journalled by the link manager)
                    self.user_memory.track_links(new_links)
                    if self.db_save_enabled:
                        self.unsaved_links.extend(new_links)

                if self._should_follow_links(depth, content_is_internal):
                    self.link_manager.extract_links(soup, url, depth + 1, self._should_crawl_url,
                                                    include_images=self.config.get('crawl_images', False),
                                                    base_url=final_url)

            # Link: <...>; rel="canonical" (any content type, after the HTML
            # tags so the tag stays first when both are present)
            _apply_header_canonicals(result, response.headers.get('Link', ''))

            # Populate linked_from after all link collection is complete
            result['linked_from'] = self.link_manager.get_source_pages(url)
            result['response_time'] = round((time.time() - start_time) * 1000, 2)

            # NB: the DB batch is appended by the worker when it accepts this
            # result into crawl_results, not here. A fetch that finishes after
            # the worker stops (max_urls reached) must not reach the database,
            # or a loaded crawl would show rows the crawl never counted.
            return result

        except Exception as e:
            return self.seo_extractor.create_empty_result(
                url, depth, 0, str(e),
                error_type=classify_fetch_error(e)
            )

    async def _crawl_url_with_javascript(self, url, depth):
        """Crawl a single URL using JavaScript rendering"""
        blocked = self._robots_blocked_result(url, depth)
        if blocked:
            return blocked

        try:
            # Render page with JavaScript
            html_content, status_code, error, final_url, timing = \
                await self.js_renderer.render_page(url)

            if error:
                return self.seo_extractor.create_empty_result(
                    url, depth, status_code, error,
                    error_type=classify_fetch_error(error) if status_code == 0 else None
                )

            # Determine if URL is internal
            is_internal = self.link_manager.is_internal(url)

            # Where the content actually lives after any redirects
            final_url = final_url or url
            content_is_internal = self.link_manager.is_internal(final_url)

            # Create result structure
            result = {
                'url': url,
                'status_code': status_code,
                'error_type': None,
                'content_type': 'text/html',
                'size': len(html_content.encode('utf-8')),
                'is_internal': is_internal,
                'depth': depth,
                'title': '',
                'meta_description': '',
                'h1': '',
                'h2': [],
                'h3': [],
                'word_count': 0,
                'body_text': '',
                'heading_texts': [],
                'meta_tags': {},
                'og_tags': {},
                'twitter_tags': {},
                'canonical_url': '',
                'lang': '',
                'charset': '',
                'viewport': '',
                'robots': '',
                'author': '',
                'keywords': '',
                'generator': '',
                'theme_color': '',
                'json_ld': [],
                'analytics': {
                    'google_analytics': False,
                    'gtag': False,
                    'ga4_id': '',
                    'gtm_id': '',
                    'facebook_pixel': False,
                    'hotjar': False,
                    'mixpanel': False
                },
                'images': [],
                'external_links': 0,
                'internal_links': 0,
                'response_time': 0,
                'redirects': [],
                'hreflang': [],
                'schema_org': [],
                'linked_from': [],
                'javascript_rendered': True,
                'x_robots_tag': timing.get('x_robots_tag', '')
            }

            # Real HTTP redirects only (from the request chain); a page.url
            # changed by client-side routing is not a redirect
            if timing.get('redirects'):
                result['redirects'] = timing['redirects']
                result['redirected_to'] = final_url

            # Parse HTML
            soup = BeautifulSoup(html_content, 'html.parser')

            # Extract comprehensive data
            self.seo_extractor.extract_basic_seo_data(soup, result)
            self.seo_extractor.extract_meta_tags(soup, result)
            self.seo_extractor.extract_opengraph_tags(soup, result)
            self.seo_extractor.extract_twitter_tags(soup, result)
            self.seo_extractor.extract_json_ld(soup, result)
            self.seo_extractor.extract_analytics_tracking(soup, html_content, result)
            self.seo_extractor.extract_images(soup, final_url, result)
            self.seo_extractor.extract_link_counts(soup, result, self.base_domain)
            self.seo_extractor.extract_hreflang(soup, result)
            self.seo_extractor.extract_schema_org(soup, result)
            self._apply_custom_extraction(soup, html_content, result)
            _apply_header_canonicals(result, timing.get('link_header', ''))

            # Collect all links (returns only the ones new to this crawl)
            new_links = self.link_manager.collect_all_links(soup, url, self.crawl_results,
                                                            base_url=final_url)

            # Track + batch new links
            if new_links:
                self._head_check_new_links(new_links, result, depth + 1)

                # (link events were journalled by the link manager)
                self.user_memory.track_links(new_links)
                if self.db_save_enabled:
                    self.unsaved_links.extend(new_links)

            if self._should_follow_links(depth, content_is_internal):
                self.link_manager.extract_links(soup, url, depth + 1, self._should_crawl_url,
                                                include_images=self.config.get('crawl_images', False),
                                                base_url=final_url)

            # Populate linked_from after all link collection is complete
            result['linked_from'] = self.link_manager.get_source_pages(url)
            # The render wait is a setting, not slowness,
            # so keep it out of response_time (issue #93).
            result['response_time'] = round(timing.get('response_ms') or 0, 2)
            result['render_time'] = round(timing.get('render_ms') or 0, 2)

            # NB: the DB batch is appended by the worker when it accepts this
            # result into crawl_results, not here. A fetch that finishes after
            # the worker stops (max_urls reached) must not reach the database,
            # or a loaded crawl would show rows the crawl never counted.
            return result

        except Exception as e:
            return self.seo_extractor.create_empty_result(
                url, depth, 0, f'JavaScript rendering error: {str(e)}',
                error_type=classify_fetch_error(e)
            )

    async def _crawl_async_with_js(self):
        """Async crawling loop for JavaScript rendering"""
        try:
            # Initialize JavaScript renderer
            await self.js_renderer.initialize()

            max_workers = self.config.get('js_max_concurrent_pages', 3)
            active_tasks = set()

            while self.is_running and self.pages_crawled < self.config['max_urls']:
                # Check if paused
                if self.is_paused:
                    await asyncio.sleep(1)
                    continue

                # Submit new tasks - fill ALL available slots
                while len(active_tasks) < max_workers:
                    url_info = self.link_manager.get_next_url()
                    if not url_info:
                        break

                    current_url, depth = url_info

                    if depth <= self.config['max_depth']:
                        # SMOOTH RATE LIMITING: Only apply if delay > 0
                        if self.config.get('delay', 0) > 0:
                            self.rate_limiter.acquire()

                        # Create task
                        task = asyncio.create_task(self._crawl_url_with_javascript(current_url, depth))
                        active_tasks.add(task)

                # Process completed tasks
                if active_tasks:
                    done, active_tasks = await asyncio.wait(active_tasks, timeout=0.01, return_when=asyncio.FIRST_COMPLETED)

                    for task in done:
                        try:
                            result = await task
                            if result:
                                self._finalize_result(result)
                                with self.results_lock:
                                    self.crawl_results.append(result)
                                    self.stats['crawled'] += 1
                                    self.pages_crawled += 1
                                    self.stats['depth'] = max(self.stats['depth'], result.get('depth', 0))
                                    print(f"Added URL to results (JS): {result['url']} - Total in results: {len(self.crawl_results)}")
                                    self.event_log.emit('url', self._client_url_data(result))
                                    if self.db_save_enabled:
                                        self.unsaved_urls.append(result)

                                # Track per-user memory
                                self.user_memory.track_url(result)

                                # Detect issues
                                issues_before = len(self.issue_detector.detected_issues)
                                self.issue_detector.detect_issues(result)
                                issues_after = len(self.issue_detector.detected_issues)

                                # Track + batch new issues
                                if issues_after > issues_before:
                                    new_issues = self.issue_detector.detected_issues[issues_before:issues_after]
                                    self.event_log.emit_many('issue', new_issues)
                                    self.user_memory.track_issues(new_issues)
                                    if self.db_save_enabled:
                                        self.unsaved_issues.extend(new_issues)

                                if (self.db_save_enabled and
                                        len(self.unsaved_urls) >= self.batch_save_size):
                                    self._save_batch_to_db()
                        except Exception as e:
                            print(f"Error in async crawl task: {e}")

                # Demo mode: check per-user memory limit
                if self.config.get('demo_mode') and self.user_memory.total_bytes >= self.config.get('demo_memory_limit_bytes', 0):
                    print(f"DEMO MODE: Per-user memory limit reached ({self.user_memory.total_mb:.0f}MB)")
                    self._demo_limit_reached = True
                    break

                # Check completion (sitemap discovery may still be feeding
                # the queue in the background — don't quit early)
                link_stats = self.link_manager.get_stats()
                if link_stats['pending'] == 0 and len(active_tasks) == 0:
                    if not self._sitemap_discovery_done:
                        await asyncio.sleep(0.2)
                        continue
                    print("No more URLs to crawl")
                    break

                await asyncio.sleep(0.001)

            # Skip post-processing if demo limit was hit
            if not self._demo_limit_reached:
                # Run PageSpeed if enabled
                if self.config.get('enable_pagespeed', False):
                    self.is_running_pagespeed = True
                    self._run_pagespeed_analysis()
                    self.is_running_pagespeed = False

        finally:
            if not self._demo_limit_reached:
                # Update all linked_from fields before completing
                self._update_all_linked_from()

                # Run duplication detection on all crawled content
                if self.issue_detector and self.config.get('enable_duplication_check', True):
                    print("Running duplication detection...")
                    duplication_threshold = self.config.get('duplication_threshold', 0.85)
                    self._detect_duplication_issues(duplication_threshold)
                    print(f"Duplication detection complete. Total issues: {len(self.issue_detector.get_issues())}")

                self._run_crawl_analysis()

            # Save final data and set appropriate status
            if self.db_save_enabled and self.crawl_id:
                self._save_batch_to_db(force=True)
                if not self._demo_limit_reached:
                    self._persist_analysis()
                from src.crawl_db import set_crawl_status
                if self._demo_limit_reached:
                    set_crawl_status(self.crawl_id, 'demo_stopped')
                else:
                    set_crawl_status(self.crawl_id, 'completed')

            # Clean up
            await self.js_renderer.cleanup()
            self.is_running = False
            print(f"Crawl completed. Discovered: {self.stats['discovered']}, Crawled: {self.stats['crawled']}")

    def _detect_duplication_issues(self, duplication_threshold):
        """Run duplication detection and journal/track/batch the new issues"""
        issues_before = len(self.issue_detector.detected_issues)
        self.issue_detector.detect_duplication_issues(self.crawl_results, duplication_threshold)
        new_issues = self.issue_detector.detected_issues[issues_before:]
        if new_issues:
            self.event_log.emit_many('issue', new_issues)
            self.user_memory.track_issues(new_issues)
            if self.db_save_enabled:
                self.unsaved_issues.extend(new_issues)

    def _finalize_result(self, result):
        """Per-row fields derived from the row itself, set before the row is
        published. Cheap: a few dict lookups, no parsing."""
        apply_indexability(result)
        if self.sitemap_urls:
            result['in_sitemap'] = result.get('url') in self.sitemap_urls

    def _update_all_linked_from(self):
        """Update linked_from field for all crawled URLs based on collected source_pages data"""
        print("Updating linked_from data for all URLs...")
        updated = []

        for result in self.crawl_results:
            sources = self.link_manager.get_source_pages(result['url'])
            if sources and sources != result.get('linked_from'):
                result['linked_from'] = sources
                updated.append(result)

        if updated:
            self.event_log.emit_many('url_update', [self._client_url_data(u) for u in updated])
        print(f"Updated linked_from data for {len(updated)} URLs")

    def _run_crawl_analysis(self):
        """Site-wide checks once the crawl is done (see crawl_analysis).

        Rows are patched in place and journalled as small 'url_patch' events
        carrying only the changed fields, so the end-of-crawl update costs
        a few bytes per URL rather than a second copy of every row.
        """
        if not self.issue_detector or not self.link_manager:
            return
        started = time.time()
        print("Running crawl analysis...")
        try:
            with self.results_lock:
                rows = list(self.crawl_results)
            with self.link_manager.links_lock:
                links = list(self.link_manager.all_links)

            analyzer = CrawlAnalyzer(self.issue_detector._should_exclude)
            patches, issues = analyzer.analyze(
                rows, links, sitemap_urls=self.sitemap_urls, start_url=self.start_url)

            if patches:
                self.event_log.emit_many(
                    'url_patch', [{'url': url, **fields} for url, fields in patches.items()])
            if issues:
                with self.issue_detector.issues_lock:
                    self.issue_detector.detected_issues.extend(issues)
                self.event_log.emit_many('issue', issues)
                self.user_memory.track_issues(issues)
                if self.db_save_enabled:
                    self.unsaved_issues.extend(issues)
            print(f"Crawl analysis complete in {time.time() - started:.1f}s: "
                  f"{len(patches)} rows updated, {len(issues)} issues")
        except Exception as e:
            print(f"Crawl analysis failed: {e}")
            import traceback
            traceback.print_exc()

    def _persist_analysis(self):
        """Write the end-of-crawl fields to rows saved earlier in the crawl.

        Runs after the final batch save, as one executemany over the
        (crawl_id, url) index. linked_from goes with it: rows saved mid-crawl
        otherwise keep the partial list they had when they were saved.
        """
        if not self.db_save_enabled or not self.crawl_id:
            return
        try:
            from src.crawl_db import update_url_analysis
            with self.results_lock:
                rows = list(self.crawl_results)
            update_url_analysis(self.crawl_id, rows)
        except Exception as e:
            print(f"Error saving crawl analysis: {e}")

    def _head_check_new_links(self, new_links, result, depth):
        """HEAD-check a page's new image links and uncrawled external links.

        Off-domain images are checked whatever crawl_external says: they are
        assets of the page embedding them, and sites on Wix, Shopify,
        Squarespace etc. serve every image from a CDN host. External links
        are checked when crawl_external is off, so the External tab still
        lists them (with status) without crawling the other site.
        """
        image_links = [l for l in new_links if l.get('placement') == 'image']
        if image_links:
            self._head_check_links(image_links, depth)
            broken = [l for l in image_links
                      if l.get('target_status') is not None
                      and (l['target_status'] >= 400 or l['target_status'] == 0)]
            if broken:
                result['broken_images'] = [
                    {'url': l['target_url'], 'status': l['target_status']}
                    for l in broken
                ]

        # List mode checks the list itself, so outbound links
        # are recorded but left unprobed
        if self.config.get('list_mode'):
            return

        if not self.config.get('crawl_external', False):
            external_links = [l for l in new_links
                              if l.get('placement') != 'image' and not l.get('is_internal')
                              and urlparse(l['target_url']).scheme in ('http', 'https')]
            if external_links:
                self._head_check_links(external_links, depth, link_check_only=True)

    def _head_check_links(self, links, depth=0, link_check_only=False):
        """HEAD-check link targets that won't be fetched as crawl targets.

        Uses a per-crawl cache so the same URL is only checked once even if
        it appears on many pages.  Runs up to 5 checks in parallel, capped at
        50 URLs per call to avoid blocking the crawl.

        URLs that won't be fetched as full crawl targets get a result row
        synthesized from the HEAD response so they appear in the Images /
        External tabs without downloading the body. link_check_only marks
        rows for links to sites that were not crawled, which the Overview
        leaves out.
        """
        # Statuses set here are journalled at the end: these links were already
        # announced by the link manager, so the UI only learns about a HEAD
        # result if we emit an update for it
        mutated = []

        to_check = []
        for link in links:
            url = link['target_url']
            cached = self._head_status_cache.get(url)
            if cached is not None:
                if link.get('target_status') != cached:
                    link['target_status'] = cached
                    mutated.append(link)
            elif link.get('target_status') is None:
                to_check.append(link)

        if not to_check:
            self._emit_link_updates(mutated)
            return

        def _head_check(link):
            url = link['target_url']
            content_type = ''
            size = 0
            try:
                resp = self.session.head(url, timeout=5, allow_redirects=True)
                # Plenty of servers refuse HEAD but serve GET; confirm with a
                # streamed GET whose body is never read
                if resp.status_code in (403, 405, 501):
                    resp.close()
                    resp = self.session.get(url, timeout=5, allow_redirects=True, stream=True)
                    resp.close()
                link['target_status'] = resp.status_code
                content_type = resp.headers.get('content-type', '').split(';')[0]
                try:
                    size = int(resp.headers.get('content-length') or 0)
                except ValueError:
                    size = 0
            except Exception:
                link['target_status'] = 0
            self._head_status_cache[url] = link['target_status']

            # Skip synthesis for URLs crawled for real. List mode
            # keeps its rows to exactly the listed URLs.
            if self.config.get('list_mode'):
                return
            if not self._should_crawl_url(url):
                self._record_head_result(url, link['target_status'], content_type, size, depth,
                                         link_check_only)

        batch = to_check[:50]
        with ThreadPoolExecutor(max_workers=min(HEAD_CHECK_WORKERS, len(batch))) as pool:
            pool.map(_head_check, batch)

        mutated.extend(batch)
        self._emit_link_updates(mutated)

    def _emit_link_updates(self, links):
        """Journal status changes made to links outside the link manager"""
        if links:
            self.event_log.emit_many('link_update', links)

    def _record_head_result(self, url, status_code, content_type, size, depth,
                            link_check_only=False):
        """Add a result row for a URL from its HEAD response (no body download)"""
        sources = self.link_manager.get_source_pages(url)

        with self.results_lock:
            if url in self._synthesized_urls:
                return
            self._synthesized_urls.add(url)

            result = self.seo_extractor.create_empty_result(url, depth, status_code)
            result['content_type'] = content_type
            result['size'] = size
            result['is_internal'] = self.link_manager.is_internal(url)
            result['linked_from'] = sources
            result['link_check_only'] = link_check_only
            self._finalize_result(result)
            self.crawl_results.append(result)
            self.stats['crawled'] += 1
            # a result counts as discovered (issue #94)
            self.link_manager.mark_discovered(url)
            self.event_log.emit('url', self._client_url_data(result))
            if self.db_save_enabled:
                self.unsaved_urls.append(result)

        self.user_memory.track_url(result)

    def _should_crawl_url(self, url):
        """Check if URL should be crawled based on settings"""
        parsed = urlparse(url)

        # Check external domain policy
        if not self.config['crawl_external']:
            if not self.link_manager.is_internal(url):
                return False

        # Check robots.txt
        if self.config['respect_robots']:
            if not self._check_robots_txt(url):
                return False

        # Check file extensions
        path = parsed.path.lower()
        if '.' in path:
            extension = path.split('.')[-1]

            if extension in self.config['exclude_extensions']:
                return False

            # "Crawl Images" setting lets image URLs through the include filter
            if extension in IMAGE_EXTENSIONS and self.config.get('crawl_images', False):
                pass
            elif self.config['include_extensions'] and extension not in self.config['include_extensions']:
                return False

        # Check URL patterns
        if self.config['exclude_patterns']:
            for pattern in self.config['exclude_patterns']:
                if pattern and re.search(pattern, url):
                    return False

        if self.config['include_patterns']:
            pattern_match = False
            for pattern in self.config['include_patterns']:
                if pattern and re.search(pattern, url):
                    pattern_match = True
                    break
            if not pattern_match:
                return False

        return True

    def _check_robots_txt(self, url):
        """Check if URL is allowed by robots.txt"""
        try:
            parsed = urlparse(url)
            robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"

            with self._robots_locks_guard:
                host_lock = self._robots_locks.setdefault(robots_url, threading.Lock())
            with host_lock:
                return self._robots_allows(robots_url, url)

        except Exception:
            return True

    def _robots_allows(self, robots_url, url):
        """Fetch (once) and consult robots.txt; caller holds the host lock"""
        try:
            if robots_url not in self._robots_cache:
                rp = RobotFileParser()
                rp.set_url(robots_url)
                try:
                    # Fetch robots.txt with our session (proper User-Agent)
                    # instead of rp.read() which uses urllib with Python's
                    # default UA — many servers return 403 for that, causing
                    # RobotFileParser to set disallow_all=True and block everything.
                    response = self.session.get(robots_url, timeout=10)
                    if response.status_code in (401, 403):
                        rp.disallow_all = True
                    elif response.status_code >= 400:
                        rp.allow_all = True
                    else:
                        rp.parse(response.text.splitlines())
                    self._robots_cache[robots_url] = rp
                except:
                    return True

            rp = self._robots_cache[robots_url]
            user_agent = self.config.get('user_agent', '*')
            return rp.can_fetch(user_agent, url)

        except Exception:
            return True

    def _run_pagespeed_analysis(self):
        """Run PageSpeed analysis on selected pages"""
        try:
            selected_pages = self._select_pages_for_pagespeed()

            if not selected_pages:
                print("No suitable pages found for PageSpeed analysis")
                return

            print(f"Running PageSpeed analysis on {len(selected_pages)} pages...")

            pagespeed_results = []
            for i, page_url in enumerate(selected_pages):
                if not self.is_running:
                    print("PageSpeed analysis cancelled")
                    return

                print(f"Analyzing page {i+1}/{len(selected_pages)}: {page_url}")

                # Mobile analysis
                mobile_result = self._call_pagespeed_api(page_url, 'mobile')
                time.sleep(2)

                if not self.is_running:
                    return

                # Desktop analysis
                desktop_result = self._call_pagespeed_api(page_url, 'desktop')

                pagespeed_results.append({
                    'url': page_url,
                    'mobile': mobile_result,
                    'desktop': desktop_result,
                    'analysis_date': time.strftime('%Y-%m-%d %H:%M:%S')
                })

                if i < len(selected_pages) - 1:
                    time.sleep(3)

            self.stats['pagespeed_results'] = pagespeed_results
            print(f"PageSpeed analysis completed for {len(pagespeed_results)} pages")

        except Exception as e:
            print(f"Error running PageSpeed analysis: {e}")

    def _select_pages_for_pagespeed(self):
        """Select homepage and 2 category pages for PageSpeed analysis"""
        selected_pages = []

        # Find homepage
        homepage = None
        min_path_length = float('inf')

        for result in self.crawl_results:
            if result.get('status_code') == 200 and result.get('is_internal'):
                url = result['url']
                parsed = urlparse(url)
                path = parsed.path.rstrip('/')

                if path == '' or path == '/':
                    homepage = url
                    break
                elif len(path) < min_path_length:
                    homepage = url
                    min_path_length = len(path)

        if homepage:
            selected_pages.append(homepage)

        # Find category pages
        category_pages = []
        for result in self.crawl_results:
            if result.get('status_code') == 200 and result.get('is_internal'):
                url = result['url']
                parsed = urlparse(url)
                path = parsed.path.strip('/')

                if path and '/' not in path and url != homepage:
                    category_pages.append(url)

        selected_pages.extend(category_pages[:2])
        return selected_pages

    def _call_pagespeed_api(self, url, strategy='mobile', retries=3):
        """Call Google PageSpeed Insights API"""
        import random

        try:
            api_url = "https://www.googleapis.com/pagespeedonline/v5/runPagespeed"
            params = {
                'url': url,
                'strategy': strategy,
                'category': 'performance'
            }

            if self.config.get('google_api_key'):
                params['key'] = self.config['google_api_key']

            for attempt in range(retries + 1):
                try:
                    response = requests.get(api_url, params=params, timeout=60)

                    if response.status_code == 200:
                        data = response.json()
                        lighthouse_result = data.get('lighthouseResult', {})
                        audits = lighthouse_result.get('audits', {})
                        categories = lighthouse_result.get('categories', {})

                        performance_score = None
                        if 'performance' in categories:
                            score = categories['performance'].get('score')
                            if score is not None:
                                performance_score = int(score * 100)

                        metrics = {}

                        if 'first-contentful-paint' in audits:
                            fcp = audits['first-contentful-paint'].get('numericValue')
                            metrics['first_contentful_paint'] = round(fcp / 1000, 2) if fcp else None

                        if 'largest-contentful-paint' in audits:
                            lcp = audits['largest-contentful-paint'].get('numericValue')
                            metrics['largest_contentful_paint'] = round(lcp / 1000, 2) if lcp else None

                        if 'cumulative-layout-shift' in audits:
                            cls = audits['cumulative-layout-shift'].get('numericValue')
                            metrics['cumulative_layout_shift'] = round(cls, 3) if cls else None

                        if 'max-potential-fid' in audits:
                            fid = audits['max-potential-fid'].get('numericValue')
                            metrics['first_input_delay'] = round(fid, 2) if fid else None

                        if 'speed-index' in audits:
                            si = audits['speed-index'].get('numericValue')
                            metrics['speed_index'] = round(si / 1000, 2) if si else None

                        if 'interactive' in audits:
                            tti = audits['interactive'].get('numericValue')
                            metrics['time_to_interactive'] = round(tti / 1000, 2) if tti else None

                        return {
                            'success': True,
                            'performance_score': performance_score,
                            'metrics': metrics,
                            'strategy': strategy
                        }

                    elif response.status_code == 429:
                        if attempt < retries:
                            delay = (2 ** attempt) * random.uniform(0.5, 1.5)
                            print(f"Rate limited, retrying in {delay:.1f} seconds...")
                            time.sleep(delay)
                            continue

                    return {
                        'success': False,
                        'error': f"API returned status {response.status_code}",
                        'strategy': strategy
                    }

                except requests.exceptions.RequestException as e:
                    if attempt < retries:
                        time.sleep(3)
                        continue
                    return {
                        'success': False,
                        'error': f"Network error: {str(e)}",
                        'strategy': strategy
                    }

        except Exception as e:
            return {
                'success': False,
                'error': str(e),
                'strategy': strategy
            }
