"""JavaScript rendering handler using Playwright"""
import asyncio
import threading
import time
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError
from urllib.parse import unquote, urlparse, urlsplit


def playwright_proxy(config):
    """The configured proxy as Playwright's proxy option, or None when proxying is off."""
    proxy_url = config.get('proxy_url')
    if not config.get('enable_proxy') or not proxy_url:
        return None

    parts = urlsplit(proxy_url)
    if not parts.scheme or not parts.hostname:
        return None

    # Playwright takes credentials as separate fields, not inside the server URL
    server = f'{parts.scheme}://{parts.hostname}'
    if parts.port:
        server += f':{parts.port}'
    proxy = {'server': server}
    if parts.username:
        proxy['username'] = unquote(parts.username)
        proxy['password'] = unquote(parts.password or '')
    return proxy


class JavaScriptRenderer:
    """Handles JavaScript rendering for dynamic content using Playwright"""

    def __init__(self, config):
        self.config = config
        self.playwright = None
        self.browser = None
        self.page_pool = []
        self.pool_lock = threading.Lock()
        # Set by the crawler when archiving: every network response of a page goes to the WARC
        self.archiver = None

    async def initialize(self):
        """Initialize Playwright browser and page pool"""
        try:
            print("Starting Playwright browser...")
            self.playwright = await async_playwright().start()

            # Choose browser based on configuration
            browser_type = self.config.get('js_browser', 'chromium').lower()
            headless = self.config.get('js_headless', True)
            proxy = playwright_proxy(self.config)

            if browser_type == 'firefox':
                self.browser = await self.playwright.firefox.launch(headless=headless, proxy=proxy)
            elif browser_type == 'webkit':
                self.browser = await self.playwright.webkit.launch(headless=headless, proxy=proxy)
            else:  # Default to chromium
                args = ['--no-sandbox', '--disable-dev-shm-usage'] if headless else []
                self.browser = await self.playwright.chromium.launch(headless=headless, args=args, proxy=proxy)

            # Create page pool
            max_pages = self.config.get('js_max_concurrent_pages', 3)
            for i in range(max_pages):
                context = await self.browser.new_context(
                    user_agent=self.config.get('js_user_agent', 'LibreCrawl/1.0 (Web Crawler with JavaScript)'),
                    viewport={
                        'width': self.config.get('js_viewport_width', 1920),
                        'height': self.config.get('js_viewport_height', 1080)
                    }
                )
                page = await context.new_page()
                page.set_default_timeout(self.config.get('js_timeout', 30) * 1000)
                self.page_pool.append(page)

            print(f"JavaScript rendering initialized with {len(self.page_pool)} browser pages")

        except Exception as e:
            print(f"Failed to initialize JavaScript rendering: {e}")
            await self.cleanup()
            raise

    async def cleanup(self):
        """Clean up Playwright browser and resources"""
        try:
            if self.page_pool:
                for page in self.page_pool:
                    try:
                        await page.context.close()
                    except:
                        pass
                self.page_pool.clear()

            if self.browser:
                await self.browser.close()
                self.browser = None

            if self.playwright:
                await self.playwright.stop()
                self.playwright = None

            print("JavaScript rendering resources cleaned up")

        except Exception as e:
            print(f"Error during JavaScript cleanup: {e}")

    async def get_page(self):
        """Get an available page from the pool"""
        with self.pool_lock:
            if self.page_pool:
                return self.page_pool.pop()
        return None

    async def return_page(self, page):
        """Return a page to the pool"""
        with self.pool_lock:
            self.page_pool.append(page)

    @staticmethod
    def _response_ms(response, navigation_ms):
        """How long the server actually took, from the browser's own timings.

        Falls back to the measured navigation time when timing data is missing.
        """
        try:
            timing = response.request.timing if response else None
            if timing:
                for key in ('responseEnd', 'responseStart'):
                    value = timing.get(key)
                    if value and value > 0:
                        return float(value)
        except Exception:
            pass
        return navigation_ms

    @staticmethod
    async def _redirect_chain(response):
        """HTTP redirect hops before the final response, oldest first, in the
        same shape the requests path records: [{'url', 'status_code'}]."""
        hops = []
        try:
            request = response.request.redirected_from if response else None
            while request is not None and len(hops) < 30:
                hop_response = await request.response()
                hops.append({'url': request.url,
                             'status_code': hop_response.status if hop_response else None})
                request = request.redirected_from
        except Exception:
            return []
        hops.reverse()
        return hops

    async def render_page(self, url):
        """
        Render a page with JavaScript and return the HTML content

        Returns:
            tuple: (html_content, status_code, error_message, final_url, timing)
            final_url is where the page ended up after any redirects.
            timing carries response_ms (the server's own response, excluding the
            configured render wait) and render_ms (the whole render). Keeping
            them apart matters because js_wait_time is a deliberate sleep, and
            counting it as response time flags every page as slow.
        """
        page = None
        empty_timing = {'response_ms': 0.0, 'render_ms': 0.0}
        captured_responses = []
        capturing = False

        # A plain function: Playwright can't attach its bookkeeping to built-ins like list.append
        def capture(response):
            captured_responses.append(response)

        try:
            page = await self.get_page()
            if not page:
                return None, 0, "No JavaScript page available", None, empty_timing
            if self.archiver:
                page.on('response', capture)
                capturing = True

            # Navigate to the page
            try:
                started = time.monotonic()
                response = await page.goto(
                    url,
                    wait_until='domcontentloaded',
                    timeout=self.config.get('js_timeout', 30) * 1000
                )
                navigation_ms = (time.monotonic() - started) * 1000
                response_ms = self._response_ms(response, navigation_ms)

                # Wait for JavaScript to render
                await asyncio.sleep(self.config.get('js_wait_time', 3))

                # Get the rendered HTML content
                html_content = await page.content()
                await self._archive_responses(captured_responses)
                status_code = response.status if response else 200
                render_ms = (time.monotonic() - started) * 1000

                # Besides timings, carry the response details the crawler
                # needs for indexability: X-Robots-Tag and redirect hops
                headers = response.headers if response else {}
                return html_content, status_code, None, page.url, {
                    'response_ms': response_ms, 'render_ms': render_ms,
                    'x_robots_tag': headers.get('x-robots-tag', ''),
                    'link_header': headers.get('link', ''),
                    'redirects': await self._redirect_chain(response)}

            except PlaywrightTimeoutError:
                return None, 0, "JavaScript rendering timeout", None, empty_timing
            except Exception as e:
                return None, 0, f"Navigation error: {str(e)}", None, empty_timing

        except Exception as e:
            return None, 0, f"JavaScript rendering error: {str(e)}", None, empty_timing

        finally:
            if page:
                if capturing:
                    page.remove_listener('response', capture)
                await self.return_page(page)

    async def _archive_responses(self, responses):
        """Write each captured response the crawl hasn't archived yet."""
        max_bytes = self.config.get('max_file_size') or None
        for response in responses:
            if not self.archiver:
                return
            if not response.url.startswith(('http://', 'https://')) or not self.archiver.claim(response.url):
                continue
            body = b''
            if not 300 <= response.status < 400:
                try:
                    body = await response.body()
                except Exception:
                    continue  # Body gone, e.g. an aborted or evicted request
            if max_bytes and len(body) > max_bytes:
                continue
            headers = [(h['name'], h['value']) for h in await response.headers_array()]
            try:
                self.archiver.write_response(response.url, response.status, headers, body)
            except OSError as e:
                print(f"Web archive disabled for this crawl, writing failed: {e}")
                self.archiver = None

    def should_use_javascript(self, url):
        """Determine if a URL should use JavaScript rendering"""
        parsed = urlparse(url)
        path = parsed.path.lower()

        # Skip if it's clearly a non-HTML resource
        if path.endswith(('.pdf', '.jpg', '.jpeg', '.png', '.gif', '.css', '.js', '.xml', '.txt', '.zip')):
            return False

        return True
