from __future__ import annotations

import base64
import random
import re
import shutil
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

from speedy_scraper.linkedin import normalize_linkedin_url
from speedy_scraper.models import SearchPage, SearchResult
from speedy_scraper.runtime import requires_headless
from speedy_scraper.text import clean_spaces


class SourceError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        disable_source: bool = False,
        challenge: bool = False,
    ):
        super().__init__(message)
        self.disable_source = disable_source
        self.challenge = challenge


GOOGLE_CHALLENGE_SOURCE = "google_browser"
GOOGLE_AI_MODE_SOURCE = "google_ai_mode"
GOOGLE_SOURCES = frozenset({GOOGLE_CHALLENGE_SOURCE, GOOGLE_AI_MODE_SOURCE})


def _is_google_source(name: str) -> bool:
    return str(name or "") in GOOGLE_SOURCES


def _system_chromium_path() -> str | None:
    """Locate a system-installed Chromium/Chrome binary (e.g. on Streamlit Cloud)."""
    for candidate in ("chromium", "chromium-browser", "google-chrome"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def _launch_with_fallback(launcher: Any, *, options: dict[str, Any], channel: str | None) -> Any:
    """Try requested channel, then Playwright bundled Chromium, then system Chromium."""
    options = dict(options)
    if requires_headless():
        options["headless"] = True
    attempts: list[dict[str, Any]] = [dict(options)]
    if channel:
        no_channel = {k: v for k, v in options.items() if k != "channel"}
        attempts.append(no_channel)
    system_bin = _system_chromium_path()
    if system_bin:
        sys_opts = {k: v for k, v in options.items() if k != "channel"}
        sys_opts["executable_path"] = system_bin
        attempts.append(sys_opts)
    last_exc: Exception | None = None
    for attempt in attempts:
        try:
            return launcher(**attempt)
        except Exception as exc:
            last_exc = exc
    assert last_exc is not None
    details = str(last_exc)
    if any(marker in details.lower() for marker in (
        "executable doesn't exist", "error while loading shared libraries",
        "host system is missing dependencies",
    )):
        raise SourceError(
            "Browser installation is incomplete. Install Chromium and its Linux libraries "
            "in the deployment build with `python -m playwright install --with-deps chromium`, "
            "then rebuild/redeploy. This is a browser setup error, not a CAPTCHA. "
            f"Original error: {details}",
            disable_source=True,
        ) from last_exc
    raise last_exc


class _BrowserRuntime:
    """Own one Playwright driver per worker process and share it across sources."""

    def __init__(self) -> None:
        self._playwright: Any = None
        self._browsers: dict[tuple[bool, str | None], Any] = {}

    def playwright(self) -> Any:
        if self._playwright is not None:
            return self._playwright
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:  # pragma: no cover - import environment issue
            raise SourceError(f"Playwright is not available: {exc}") from exc
        self._playwright = sync_playwright().start()
        return self._playwright

    def browser(
        self,
        *,
        headless: bool,
        channel: str | None,
        args: list[str],
    ) -> Any:
        key = (headless, channel)
        browser = self._browsers.get(key)
        if browser is not None and browser.is_connected():
            return browser
        options: dict[str, Any] = {"headless": headless, "args": args}
        if channel:
            options["channel"] = channel
        browser = _launch_with_fallback(
            self.playwright().chromium.launch,
            options=options,
            channel=channel,
        )
        self._browsers[key] = browser
        return browser

    def persistent_context(
        self,
        profile_dir: Path,
        *,
        headless: bool,
        channel: str | None,
        args: list[str],
        context_options: dict[str, Any],
    ) -> Any:
        options: dict[str, Any] = {
            "headless": headless,
            "args": args,
            **context_options,
        }
        if channel:
            options["channel"] = channel
        return _launch_with_fallback(
            lambda **kw: self.playwright().chromium.launch_persistent_context(
                str(profile_dir), **kw
            ),
            options=options,
            channel=channel,
        )

    def close(self) -> None:
        for browser in self._browsers.values():
            try:
                browser.close()
            except Exception:
                pass
        self._browsers.clear()
        if self._playwright is not None:
            try:
                self._playwright.stop()
            except Exception:
                pass
        self._playwright = None


_BROWSER_RUNTIME = _BrowserRuntime()


class SearchSource:
    name = "source"

    def search(self, query: str, *, max_results: int, headless: bool = True) -> list[SearchResult]:
        raise NotImplementedError

    def search_page(
        self,
        query: str,
        *,
        page: int,
        max_results: int,
        headless: bool = True,
    ) -> SearchPage:
        if page > 1:
            return SearchPage(results=[], page=page, has_next=False)
        return SearchPage(
            results=self.search(query, max_results=max_results, headless=headless),
            page=page,
            has_next=False,
        )

    def close(self) -> None:
        """Release reusable network or browser resources."""


class DdgsSource(SearchSource):
    name = "ddgs"

    def __init__(
        self,
        backends: tuple[str, ...] = ("yahoo", "duckduckgo", "brave"),
        *,
        personal_profiles_only: bool = True,
        region: str = "wt-wt",
    ):
        self.backends = backends
        self.personal_profiles_only = personal_profiles_only
        self.region = region
        self._client: Any = None

    def search(self, query: str, *, max_results: int, headless: bool = True) -> list[SearchResult]:
        return self._search(query, page=1, max_results=max_results)

    def search_page(
        self,
        query: str,
        *,
        page: int,
        max_results: int,
        headless: bool = True,
    ) -> SearchPage:
        page_number = max(1, int(page))
        results = self._search(query, page=page_number, max_results=max_results)
        return SearchPage(
            results=results,
            page=page_number,
            has_next=len(results) >= max(1, int(max_results)),
        )

    def _search(self, query: str, *, page: int, max_results: int) -> list[SearchResult]:
        from ddgs import DDGS

        if self._client is None:
            self._client = DDGS(timeout=12)

        last_error: Exception | None = None
        for backend in self.backends:
            for provider_query in _ddgs_query_variants(query):
                try:
                    kwargs = {
                        "region": self.region,
                        "safesearch": "off",
                        "max_results": max(max_results, 10),
                        "page": page,
                    }
                    if backend != "auto":
                        kwargs["backend"] = backend
                    try:
                        raw = list(self._client.text(provider_query, **kwargs))
                    except TypeError:
                        # Compatibility with older DDGS versions without page/backend.
                        raw = list(
                            self._client.text(provider_query, max_results=max_results)
                        )
                    results = _search_results_from_raw(
                        raw,
                        query=query,
                        source=self.name,
                        max_results=max_results,
                        personal_profiles_only=self.personal_profiles_only,
                    )
                    if results:
                        return results
                except Exception as exc:  # pragma: no cover - depends on live provider
                    last_error = exc
                    msg = str(exc).lower()
                    if any(tok in msg for tok in ("timed out", "timeout", "connection", "network")):
                        # Don't burn more time retrying variants against an unreachable backend.
                        break
        if last_error is None:
            return []
        # DDGS uses an exception for a normal zero-hit response on some
        # backends. Treat that as an empty company/role page, not provider
        # failure, otherwise every no-hit query becomes a recovery item.
        if _looks_like_no_results(last_error):
            return []
        raise SourceError(
            f"DDGS failed for query: {last_error}",
            disable_source=_looks_like_provider_challenge(last_error),
            challenge=_looks_like_provider_challenge(last_error),
        )


def _ddgs_query_variants(query: str) -> list[str]:
    """Prefer portable public-profile discovery before restrictive syntax.

    DDG's ``site:linkedin.com/in`` interpretation can return zero results even
    when LinkedIn profiles exist.  The relaxed query uses LinkedIn as a hint;
    parsed results must still contain a valid public profile URL.
    """
    portable = re.sub(
        r"\bintitle:(\"[^\"]+\"|[^\s()]+)",
        lambda match: match.group(1),
        query,
        flags=re.IGNORECASE,
    )
    relaxed = re.sub(
        r"\bsite:(?:[a-z]{2,3}\.|www\.)?linkedin\.com(?:/[\w/-]*)?",
        "LinkedIn",
        portable,
        flags=re.IGNORECASE,
    )
    return list(
        dict.fromkeys(
            value
            for value in (
                portable_query(query),
                clean_spaces(relaxed),
                clean_spaces(portable),
                clean_spaces(query),
            )
            if value
        )
    )


def portable_query(query: str) -> str:
    """Rewrite a Google-grade query for providers with weaker operator support.

    ``site:`` becomes a soft ``LinkedIn`` hint, ``intitle:`` is dropped and each
    ``("A" OR "B")`` synonym group keeps only its first, canonical term.
    """
    value = re.sub(
        r"\bintitle:(\"[^\"]+\"|[^\s()]+)",
        lambda match: match.group(1),
        query,
        flags=re.IGNORECASE,
    )
    value = re.sub(
        r"\bsite:(?:[a-z]{2,3}\.|www\.)?linkedin\.com(?:/[\w/-]*)?",
        "LinkedIn",
        value,
        flags=re.IGNORECASE,
    )
    value = re.sub(
        r"\((\"[^\"]+\"|[^\s()]+)(?:\s+OR\s+(?:\"[^\"]+\"|[^\s()]+))+\)",
        lambda match: match.group(1),
        value,
    )
    return clean_spaces(value)


class BrowserSearchSource(SearchSource):
    def __init__(
        self,
        *,
        name: str,
        search_url: str,
        result_selectors: tuple[str, ...],
        wait_seconds: float = 2.0,
        profile_dir: Path | None = None,
        manual_challenge_seconds: int = 0,
        browser_channel: str | None = None,
        request_interval_seconds: float = 0,
        request_jitter_seconds: float = 0,
        cooldown_every: tuple[int, int] | None = None,
        cooldown_seconds: tuple[float, float] = (0, 0),
        portable_queries: bool = False,
    ):
        self.name = name
        self.search_url = search_url
        self.result_selectors = result_selectors
        self.wait_seconds = wait_seconds
        self.profile_dir = profile_dir
        self.manual_challenge_seconds = max(0, manual_challenge_seconds)
        self.browser_channel = browser_channel
        self.request_interval_seconds = max(0.0, request_interval_seconds)
        self.request_jitter_seconds = max(0.0, request_jitter_seconds)
        # Pause for a longer, randomised break after every N requests (N itself
        # randomised). Sustained evenly spaced traffic is what search engines
        # most readily flag, more so than any single request.
        self.cooldown_every = cooldown_every
        self.cooldown_seconds = cooldown_seconds
        self.portable_queries = portable_queries
        self._requests_until_cooldown = self._next_cooldown_budget()
        self._context: Any = None
        self._page: Any = None
        self._headless: bool | None = None
        self._disabled_reason: str | None = None
        self._last_request_started_at: float | None = None
        self.challenge_callback: Callable[[str, str, int, int], None] | None = None

    def search(self, query: str, *, max_results: int, headless: bool = True) -> list[SearchResult]:
        return self.search_page(
            query,
            page=1,
            max_results=max_results,
            headless=headless,
        ).results

    def search_page(
        self,
        query: str,
        *,
        page: int,
        max_results: int,
        headless: bool = True,
    ) -> SearchPage:
        headless = headless or requires_headless()
        if self._disabled_reason:
            raise SourceError(self._disabled_reason, disable_source=True, challenge=True)
        page_number = max(1, int(page))
        page_size = min(10, max(1, int(max_results)))
        provider_query = portable_query(query) if self.portable_queries else query
        encoded = urllib.parse.quote_plus(provider_query)
        url = self.search_url.format(
            query=encoded,
            page=page_number,
            start=(page_number - 1) * page_size,
            first=(page_number - 1) * page_size + 1,
            page_size=page_size,
        )
        try:
            page_obj = self._ensure_page(headless)
            self._wait_for_request_slot(page_obj)
            self._navigate(page_obj, url=url, query=provider_query, page=page_number)
            selector = ", ".join(self.result_selectors)
            try:
                page_obj.locator(selector).first.wait_for(
                    state="attached",
                    timeout=max(1000, int(self.wait_seconds * 1000)),
                )
            except Exception:
                page_obj.wait_for_timeout(350)
            html = _safe_page_content(page_obj)
        except SourceError:
            self.close()
            raise
        except Exception as exc:  # pragma: no cover - browser/network dependent
            self.close()
            raise SourceError(f"{self.name} browser search failed: {exc}") from exc
        results = _parse_search_html(
            html,
            query=query,
            source=self.name,
            max_results=page_size,
            result_selectors=self.result_selectors,
            href_resolver=_browser_href_resolver(page_obj, source=self.name),
        )
        if not results and _is_google_source(self.name) and _google_forbidden_page(html):
            self._disabled_reason = (
                "Google denied this automated search request (HTTP 403); "
                "the Google browser provider has been disabled for this job"
            )
            self.close()
            raise SourceError(self._disabled_reason, disable_source=True)
        if not results and _is_google_source(self.name) and _google_ip_mismatch(html):
            self._disabled_reason = (
                "Google challenge detected because the public IP changed during the session; "
                "disable VPN, proxy, or Private Relay and retry after the network is stable"
            )
            self.close()
            raise SourceError(
                self._disabled_reason,
                disable_source=True,
                challenge=True,
            )
        waited_for_manual_challenge = False
        if not results and _challenge_page(html) and not headless and self.manual_challenge_seconds:
            waited_for_manual_challenge = True
            if self.challenge_callback is not None:
                try:
                    self.challenge_callback(
                        self.name,
                        query,
                        page_number,
                        self.manual_challenge_seconds,
                    )
                except Exception:
                    pass
            try:
                html = _wait_for_manual_challenge(page_obj, self.manual_challenge_seconds)
            except SourceError as exc:
                self._disabled_reason = str(exc)
                self.close()
                raise
            results = _parse_search_html(
                html,
                query=query,
                source=self.name,
                max_results=page_size,
                result_selectors=self.result_selectors,
                href_resolver=_browser_href_resolver(page_obj, source=self.name),
            )
        if not results and _challenge_page(html):
            self._disabled_reason = (
                f"{self.name} verification was not completed within "
                f"{self.manual_challenge_seconds} seconds; retry from the saved Google page"
                if waited_for_manual_challenge
                else f"{self.name} challenge detected; retry from the saved Google page"
            )
            self.close()
            raise SourceError(
                self._disabled_reason,
                disable_source=True,
                challenge=True,
            )
        return SearchPage(
            results=results,
            page=page_number,
            has_next=bool(results) and (_has_next_page(html) or len(results) >= page_size),
        )

    def _ensure_page(self, headless: bool):
        if self._page is not None and self._headless == headless:
            try:
                if not self._page.is_closed():
                    return self._page
            except (AttributeError, TypeError):
                return self._page
        self.close()
        stealth_args = [
            "--disable-blink-features=AutomationControlled",
            "--disable-infobars",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-size=1440,900",
        ]
        context_options: dict[str, Any] = {
            "viewport": {"width": 1440, "height": 900},
            "locale": "en-US",
            "extra_http_headers": {
                "Accept-Language": "en-US,en;q=0.9",
            },
        }
        if self.profile_dir is not None:
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            self._context = _BROWSER_RUNTIME.persistent_context(
                self.profile_dir,
                headless=headless,
                channel=self.browser_channel,
                args=stealth_args,
                context_options=context_options,
            )
        else:
            browser = _BROWSER_RUNTIME.browser(
                headless=headless,
                channel=self.browser_channel,
                args=stealth_args,
            )
            self._context = browser.new_context(**context_options)
        blocked_resource_types = _blocked_resource_types(
            headless=headless,
            manual_challenge_seconds=self.manual_challenge_seconds,
        )
        self._context.route(
            "**/*",
            lambda route: route.abort()
            if route.request.resource_type in blocked_resource_types
            else route.continue_(),
        )
        self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
        # Mask the navigator.webdriver fingerprint
        self._page.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
        self._headless = headless
        return self._page

    def _navigate(self, page_obj: Any, *, url: str, query: str, page: int) -> None:
        if not _is_google_source(self.name) or page > 1:
            page_obj.goto(url, wait_until="domcontentloaded", timeout=45000)
            return

        current_host = urllib.parse.urlparse(str(page_obj.url or "")).hostname or ""
        if not current_host.endswith("google.com") or "/sorry/" in str(page_obj.url):
            page_obj.goto(
                "https://www.google.com/?hl=en",
                wait_until="domcontentloaded",
                timeout=45000,
            )
        self._accept_google_consent(page_obj)
        query_box = page_obj.locator("textarea[name='q'], input[name='q']").first
        try:
            query_box.wait_for(state="visible", timeout=5000)
        except Exception:
            # Preserve the challenge/consent HTML so the caller can classify it accurately.
            return
        query_box.click()
        query_box.fill("")
        type_query = getattr(query_box, "press_sequentially", None)
        if callable(type_query):
            type_query(query, delay=random.randint(45, 110))
        else:
            query_box.fill(query)
        wait_for_timeout = getattr(page_obj, "wait_for_timeout", None)
        if callable(wait_for_timeout):
            wait_for_timeout(random.randint(300, 900))
        pre_nav_url = str(page_obj.url or "")
        query_box.press("Enter")
        try:
            # Wait for the URL to change, confirming navigation has actually started,
            # then wait for the page to reach domcontentloaded.
            wait_for_function = getattr(page_obj, "wait_for_function", None)
            if callable(wait_for_function):
                wait_for_function(
                    "url => window.location.href !== url",
                    pre_nav_url,
                    timeout=8000,
                )
            page_obj.wait_for_load_state("domcontentloaded", timeout=45000)
        except Exception:
            # Google can update the result page without a traditional navigation event.
            wait_for_timeout = getattr(page_obj, "wait_for_timeout", None)
            if callable(wait_for_timeout):
                wait_for_timeout(800)

    @staticmethod
    def _accept_google_consent(page_obj: Any) -> None:
        """Dismiss Google's first-run consent sheet when it is present."""
        for selector in (
            "button:has-text('Accept all')",
            "button:has-text('I agree')",
            "button[aria-label='Accept all']",
        ):
            try:
                button = page_obj.locator(selector).first
                if button.is_visible(timeout=300):
                    button.click()
                    page_obj.wait_for_timeout(500)
                    return
            except Exception:
                continue

    def _wait_for_request_slot(self, page_obj: Any) -> None:
        if self._last_request_started_at is not None:
            target_interval = self.request_interval_seconds + random.uniform(
                0,
                self.request_jitter_seconds,
            )
            if self._requests_until_cooldown is not None:
                self._requests_until_cooldown -= 1
                if self._requests_until_cooldown <= 0:
                    target_interval += random.uniform(*self.cooldown_seconds)
                    self._requests_until_cooldown = self._next_cooldown_budget()
            remaining = target_interval - (time.monotonic() - self._last_request_started_at)
            if remaining > 0:
                page_obj.wait_for_timeout(int(remaining * 1000))
        self._last_request_started_at = time.monotonic()

    def _next_cooldown_budget(self) -> int | None:
        if not self.cooldown_every:
            return None
        return random.randint(*self.cooldown_every)

    def close(self) -> None:
        for resource in (self._page, self._context):
            if resource is not None:
                try:
                    resource.close()
                except Exception:
                    pass
        self._page = None
        self._context = None
        self._headless = None


GOOGLE_SEARCH_URL = (
    "https://www.google.com/search?q={query}&start={start}&num={page_size}"
    "&filter=0&hl=en&pws=0&tbs=li:1&nfpr=1"
)
GOOGLE_RESULT_SELECTORS = ("div.MjjYud", "div.tF2Cxc", "div.g")
GOOGLE_AI_MODE_URL = "https://www.google.com/search?udm=50&hl=en&q={query}"
AI_MODE_MAX_WAIT_SECONDS = 35
_AI_MODE_READY_MARKER = "ai mode response is ready"
_AI_MODE_REPLY_START = re.compile(r"^AI Mode reply for\b.*$", re.IGNORECASE | re.MULTILINE)
_AI_MODE_REPLY_END = re.compile(
    r"^(?:AI can make mistakes|AI responses may include mistakes|Skip to previous prompt)\b",
    re.IGNORECASE | re.MULTILINE,
)
_PERSON_NAME = r"(?P<name>[A-Z][A-Za-z'’.\-]+(?:\s+[A-Z][A-Za-z'’.\-]*){1,3})"
_PERSON_LINE_PATTERNS = (
    re.compile(rf"^{_PERSON_NAME}\s*\((?P<title>[^)]{{3,120}})\)"),
    re.compile(rf"^{_PERSON_NAME}\s*(?:[–—:]|\s-\s|,)\s*(?P<title>.{{3,160}})$"),
)
_ROLE_HINT = re.compile(
    r"\b(?:chief|officer|head|director|vp|svp|evp|vice president|president|"
    r"founder|co-founder|cofounder|ceo|cmo|cto|coo|cro|cfo|gm|general manager|"
    r"country manager|managing director|lead|leader|manager|partner|marketing|"
    r"events?|growth|partnerships?|gtm|go-to-market|brand|sales|community)\b",
    re.IGNORECASE,
)
# Capitalised words AI Mode uses for headings and category labels that would
# otherwise look like "Firstname Lastname: Title" lines.
_NON_NAME_WORDS = {
    "about", "account", "accounts", "advertising", "ai", "apac", "asia", "brand",
    "business", "c-suite", "chief", "clear", "company", "connection", "content",
    "customer", "decision", "demand", "digital", "director", "directors", "events",
    "executive", "executives", "exit", "field", "finance", "follow", "follow-up",
    "functional", "global", "go-to-market", "growth", "gtm", "head", "heads",
    "key", "leader", "leaders", "leadership", "line", "linkedin", "local", "low",
    "makers", "managing", "mapping", "marketing", "note", "operations", "pacific",
    "partnerships", "people", "product", "regional", "request", "revenue", "role",
    "roles", "sales", "senior", "singapore", "strategy", "team", "technology",
    "the", "time", "time-boxed", "tip", "vp", "who", "why", "current", "job",
    "title", "name", "profile", "url", "position", "location", "office", "status",
    "notes", "contact", "email", "focus", "area", "responsibilities", "overview",
}


@dataclass(frozen=True)
class AiModePerson:
    """A person named in an AI Mode answer without a LinkedIn link."""

    name: str
    title: str
    context: str


class GoogleAiModeSource(BrowserSearchSource):
    """Ask Google AI Mode a natural-language question and harvest named people.

    ``site:`` queries fall through to a normal Google results page in the same
    browser session, which the company POC job uses to resolve a named person
    to their LinkedIn profile URL.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(
            name=GOOGLE_AI_MODE_SOURCE,
            search_url=GOOGLE_SEARCH_URL,
            result_selectors=GOOGLE_RESULT_SELECTORS,
            **kwargs,
        )
        self.ai_mode_url = GOOGLE_AI_MODE_URL
        self.last_unlinked_people: list[AiModePerson] = []
        # The answer body of the latest AI Mode prompt, shown to the user as-is.
        self.last_answer_text = ""

    def _navigate(self, page_obj: Any, *, url: str, query: str, page: int) -> None:
        # Typing into the box on an AI Mode page would ask AI Mode again, so
        # profile lookups load the classic results URL directly.
        page_obj.goto(url, wait_until="domcontentloaded", timeout=45000)
        self._accept_google_consent(page_obj)

    def pop_unlinked_people(self) -> list[AiModePerson]:
        people, self.last_unlinked_people = self.last_unlinked_people, []
        return people

    def search_page(
        self,
        query: str,
        *,
        page: int,
        max_results: int,
        headless: bool = True,
    ) -> SearchPage:
        if _is_operator_query(query):
            return super().search_page(
                query, page=page, max_results=max_results, headless=headless
            )
        self.last_unlinked_people = []
        self.last_answer_text = ""
        if page > 1:
            return SearchPage(results=[], page=page, has_next=False)
        headless = headless or requires_headless()
        if self._disabled_reason:
            raise SourceError(self._disabled_reason, disable_source=True, challenge=True)
        url = self.ai_mode_url.format(query=urllib.parse.quote_plus(query))
        try:
            page_obj = self._ensure_page(headless)
            self._wait_for_request_slot(page_obj)
            page_obj.goto(url, wait_until="domcontentloaded", timeout=45000)
            self._accept_google_consent(page_obj)
            html, text = _wait_for_ai_mode_answer(page_obj)
        except SourceError:
            self.close()
            raise
        except Exception as exc:  # pragma: no cover - browser/network dependent
            self.close()
            raise SourceError(f"{self.name} browser search failed: {exc}") from exc
        if _google_forbidden_page(html):
            self._disabled_reason = (
                "Google denied this automated AI Mode request (HTTP 403); "
                "the Google AI Mode provider has been disabled for this job"
            )
            self.close()
            raise SourceError(self._disabled_reason, disable_source=True)
        if _challenge_page(html) and not headless and self.manual_challenge_seconds:
            if self.challenge_callback is not None:
                try:
                    self.challenge_callback(self.name, query, 1, self.manual_challenge_seconds)
                except Exception:
                    pass
            try:
                _wait_for_manual_challenge(page_obj, self.manual_challenge_seconds)
                html, text = _wait_for_ai_mode_answer(page_obj)
            except SourceError as exc:
                self._disabled_reason = str(exc)
                self.close()
                raise
        if _challenge_page(html):
            self._disabled_reason = f"{self.name} challenge detected; retry from the saved Google page"
            self.close()
            raise SourceError(self._disabled_reason, disable_source=True, challenge=True)
        results, people = parse_ai_mode_answer(
            html,
            text,
            query=query,
            source=self.name,
            max_results=max_results,
            href_resolver=_browser_href_resolver(page_obj, source=self.name),
        )
        self.last_unlinked_people = people
        self.last_answer_text = ai_mode_reply_text(text)
        return SearchPage(results=results, page=1, has_next=False)


def _is_operator_query(query: str) -> bool:
    return bool(re.search(r"\bsite:\S", str(query or ""), re.IGNORECASE))


def _wait_for_ai_mode_answer(page_obj: Any) -> tuple[str, str]:
    """Poll until the streamed AI Mode answer stops changing."""
    deadline = time.monotonic() + AI_MODE_MAX_WAIT_SECONDS
    last_text = ""
    stable_polls = 0
    while time.monotonic() < deadline:
        page_obj.wait_for_timeout(1000)
        try:
            text = str(page_obj.evaluate("document.body ? document.body.innerText : ''") or "")
        except Exception:
            text = ""
        stable_polls = stable_polls + 1 if text and text == last_text else 0
        last_text = text
        lowered = text.lower()
        if _AI_MODE_READY_MARKER in lowered and stable_polls >= 1:
            break
        if stable_polls >= 3:
            break
        if _challenge_page_text(lowered):
            break
    return _safe_page_content(page_obj), last_text


def _challenge_page_text(lowered: str) -> bool:
    return any(
        marker in lowered
        for marker in ("unusual traffic", "recaptcha", "verify you are human", "automated queries")
    )


def ai_mode_reply_text(text: str) -> str:
    """Return only the answer body, without the prompt echo or source sidebar."""
    value = str(text or "")
    start = _AI_MODE_REPLY_START.search(value)
    if start:
        value = value[start.end():]
    end = _AI_MODE_REPLY_END.search(value)
    if end:
        value = value[: end.start()]
    return value.strip()


def parse_ai_mode_answer(
    html: str,
    text: str,
    *,
    query: str,
    source: str,
    max_results: int = 25,
    href_resolver: Callable[[str], str] | None = None,
) -> tuple[list[SearchResult], list[AiModePerson]]:
    """Extract linked LinkedIn profiles and unlinked named people from AI Mode."""
    soup = BeautifulSoup(html or "", "html.parser")
    results: list[SearchResult] = []
    seen_urls: set[str] = set()
    for anchor in soup.select("a[href]"):
        href = _unwrap_search_href(str(anchor.get("href", "")))
        if href_resolver is not None:
            href = _unwrap_search_href(href_resolver(href))
        canonical = normalize_linkedin_url(href)
        if not canonical or canonical in seen_urls:
            continue
        seen_urls.add(canonical)
        container = anchor
        for parent in anchor.parents:
            if getattr(parent, "name", "") in {"li", "p", "div"}:
                container = parent
                if len(parent.get_text(" ", strip=True)) >= 40:
                    break
        context = clean_spaces(container.get_text(" ", strip=True))[:600]
        title = clean_spaces(anchor.get_text(" ", strip=True)) or context
        results.append(SearchResult(title=title, body=context, href=href, source=source, query=query))
        if len(results) >= max_results:
            break

    reply = ai_mode_reply_text(text or soup.get_text("\n", strip=True))
    for match in re.finditer(r"(?:https?://)?(?:[a-z]{2,3}\.|www\.)?linkedin\.com/in/[\w\-%]+/?", reply):
        canonical = normalize_linkedin_url(match.group(0))
        if not canonical or canonical in seen_urls or len(results) >= max_results:
            continue
        seen_urls.add(canonical)
        line = _line_around(reply, match.start())
        results.append(SearchResult(title=line, body=line, href=canonical, source=source, query=query))

    linked_names = {normalize_text_key(result.title.split(" - ")[0].split(" – ")[0]) for result in results}
    people: list[AiModePerson] = []
    seen_names: set[str] = set()
    for raw_line in reply.splitlines():
        person = parse_ai_mode_person_line(raw_line)
        if person is None:
            continue
        key = normalize_text_key(person.name)
        if key in seen_names or key in linked_names:
            continue
        seen_names.add(key)
        people.append(person)
    return results, people


def parse_ai_mode_person_line(raw_line: str) -> AiModePerson | None:
    line = str(raw_line or "").replace("**", "")
    line = clean_spaces(re.sub(r"^\s*(?:[•*·\-–]|\d+[.)])\s*", "", line))
    if not line or len(line) > 260:
        return None
    for pattern in _PERSON_LINE_PATTERNS:
        match = pattern.match(line)
        if not match:
            continue
        name = clean_spaces(match.group("name")).strip(".,")
        title = clean_spaces(re.split(r"\s+\|\s+|\s+—\s+(?:View|See)\b", match.group("title"))[0])
        title = title.strip(" .;:,")
        if not _looks_like_person_name(name) or not _ROLE_HINT.search(title):
            return None
        return AiModePerson(name=name, title=title, context=line)
    return None


def _looks_like_person_name(name: str) -> bool:
    tokens = name.split()
    if not 2 <= len(tokens) <= 4:
        return False
    if any(token.lower().strip(".,") in _NON_NAME_WORDS for token in tokens):
        return False
    return not re.search(r"\d|&|/|@", name)


def normalize_text_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def _line_around(text: str, offset: int) -> str:
    start = text.rfind("\n", 0, offset) + 1
    end = text.find("\n", offset)
    return clean_spaces(text[start: end if end != -1 else len(text)])


def build_sources(names: list[str]) -> list[SearchSource]:
    sources: list[SearchSource] = []
    for name in names:
        key = name.strip().lower()
        if key == "ddgs":
            sources.append(DdgsSource())
        elif key == "google_browser":
            sources.append(
                BrowserSearchSource(
                    name="google_browser",
                    search_url=GOOGLE_SEARCH_URL,
                    result_selectors=GOOGLE_RESULT_SELECTORS,
                    wait_seconds=2.5,
                    profile_dir=(
                        Path(__file__).resolve().parents[1]
                        / "data"
                        / "browser_profiles"
                        / "google-search-chrome"
                    ),
                    manual_challenge_seconds=0,
                    browser_channel="chrome",
                    request_interval_seconds=8,
                    request_jitter_seconds=7,
                    cooldown_every=(10, 16),
                    cooldown_seconds=(45, 120),
                )
            )
        elif key == GOOGLE_AI_MODE_SOURCE:
            sources.append(
                GoogleAiModeSource(
                    wait_seconds=2.5,
                    # A separate profile: Chrome refuses to open one profile
                    # directory twice when google_browser runs in the same job.
                    profile_dir=(
                        Path(__file__).resolve().parents[1]
                        / "data"
                        / "browser_profiles"
                        / "google-ai-mode-chrome"
                    ),
                    manual_challenge_seconds=0,
                    browser_channel="chrome",
                    request_interval_seconds=8,
                    request_jitter_seconds=7,
                    cooldown_every=(10, 16),
                    cooldown_seconds=(45, 120),
                )
            )
        elif key == "bing_browser":
            sources.append(
                BrowserSearchSource(
                    name="bing_browser",
                    search_url="https://www.bing.com/search?q={query}&first={first}&count={page_size}",
                    result_selectors=("li.b_algo",),
                    browser_channel="chrome",
                    request_interval_seconds=4,
                    request_jitter_seconds=4,
                )
            )
        elif key == "duckduckgo_browser":
            sources.append(
                BrowserSearchSource(
                    name="duckduckgo_browser",
                    search_url=(
                        "https://html.duckduckgo.com/html/?q={query}&s={start}&kl=in-en"
                    ),
                    result_selectors=("div.result", "div.results_links", "article"),
                    browser_channel="chrome",
                    request_interval_seconds=4,
                    request_jitter_seconds=4,
                    portable_queries=True,
                )
            )
        else:
            raise ValueError(f"Unsupported source: {name}")
    return sources


def close_sources(sources: list[SearchSource]) -> None:
    for source in sources:
        try:
            source.close()
        except Exception:
            pass
    _BROWSER_RUNTIME.close()


def configure_google_challenge_wait(
    sources: list[SearchSource],
    timeout_seconds: int,
    challenge_callback: Callable[[str, str, int, int], Any] | None = None,
) -> list[SearchSource]:
    """Enable the opt-in manual recovery window without changing source factories."""
    timeout = max(0, min(300, int(timeout_seconds)))
    for source in sources:
        if _is_google_source(source.name) and hasattr(
            source, "manual_challenge_seconds"
        ):
            setattr(source, "manual_challenge_seconds", timeout)
            setattr(source, "challenge_callback", challenge_callback)
    return sources


def source_family(name: str) -> str:
    key = str(name or "").strip().lower()
    return "google" if key.startswith("google") else key


def independent_source_families(names: list[str] | set[str]) -> set[str]:
    return {family for name in names if (family := source_family(name))}


def search_source_page(
    source: SearchSource,
    query: str,
    *,
    page: int,
    max_results: int,
    headless: bool = True,
) -> SearchPage:
    """Call a page-aware source while keeping injected legacy/fake sources compatible."""
    method = getattr(source, "search_page", None)
    if callable(method):
        return method(
            query,
            page=page,
            max_results=max_results,
            headless=headless,
        )
    if page > 1:
        return SearchPage(results=[], page=page, has_next=False)
    return SearchPage(
        results=source.search(query, max_results=max_results, headless=headless),
        page=page,
        has_next=False,
    )


def _parse_search_html(
    html: str,
    *,
    query: str,
    source: str,
    max_results: int,
    result_selectors: tuple[str, ...] = (),
    href_resolver: Callable[[str], str] | None = None,
) -> list[SearchResult]:
    soup = BeautifulSoup(html, "html.parser")
    results: list[SearchResult] = []
    seen: set[str] = set()

    selector = ", ".join(result_selectors) or "li.b_algo, article, div[data-testid='result']"
    cards = soup.select(selector)
    if not cards:
        cards = soup.select("a[href*='linkedin.com/in/']")
    for card in cards:
        anchors = [card] if getattr(card, "name", "") == "a" else card.select("a[href]")
        # Search cards can contain several links to the same result. Prefer the
        # headline link so providers with opaque redirect URLs only need one
        # redirect lookup per card.
        anchors.sort(
            key=lambda anchor: (
                not bool(anchor.select_one("h3")),
                not bool(anchor.get("jsname") == "UWckNb"),
            )
        )
        for anchor in anchors:
            href = _unwrap_search_href(str(anchor.get("href", "")))
            if href_resolver is not None:
                href = _unwrap_search_href(href_resolver(href))
            if not normalize_linkedin_url(href):
                continue
            title = anchor.get_text(" ", strip=True)
            body = card.get_text(" ", strip=True) if hasattr(card, "get_text") else title
            structured_summary = _structured_result_summary(card)
            if structured_summary:
                body = clean_spaces(f"{structured_summary} {body}")
            key = normalize_linkedin_url(href)
            if key in seen:
                continue
            seen.add(key)
            results.append(SearchResult(title=title, body=body, href=href, source=source, query=query))
            if len(results) >= max_results:
                return results
            break
    return results


def _structured_result_summary(card: Any) -> str:
    """Preserve Google's location/role/company strip with explicit labels."""
    if not hasattr(card, "select_one"):
        return ""
    summary = card.select_one("div.YrbPuc")
    if summary is None:
        return ""
    parts: list[str] = []
    for child in summary.children:
        if not hasattr(child, "get_text"):
            continue
        value = clean_spaces(child.get_text(" ", strip=True))
        if value and value not in {"·", "•", "|"}:
            parts.append(value)
    if len(parts) < 3:
        return ""
    return f"Location: {parts[0]} · Title: {parts[1]} · Company: {parts[2]}"


def _browser_href_resolver(
    page_obj: Any,
    *,
    source: str,
) -> Callable[[str], str] | None:
    """Resolve provider-owned result redirects using the active browser session.

    Google began returning opaque ``/goto?url=...`` links in September 2026.
    Those tokens do not contain a client-decodable destination, but Google's
    endpoint returns the public LinkedIn URL in a normal 302 response.
    """
    if not _is_google_source(source):
        return None

    cache: dict[str, str] = {}

    def resolve(href: str) -> str:
        raw = str(href or "").strip()
        if not _is_google_goto_href(raw):
            return raw
        if raw in cache:
            return cache[raw]

        resolved = raw
        response: Any = None
        try:
            page_url = str(getattr(page_obj, "url", "") or "https://www.google.com/")
            redirect_url = urllib.parse.urljoin(page_url, raw)
            context = getattr(page_obj, "context", None)
            if callable(context):
                context = context()
            request = getattr(context, "request", None)
            if request is not None:
                response = request.get(
                    redirect_url,
                    max_redirects=0,
                    fail_on_status_code=False,
                    timeout=10000,
                )
                location = str(response.headers.get("location", ""))
                if normalize_linkedin_url(location):
                    resolved = location
        except Exception:
            # The normal parser will reject the unresolved provider URL. A
            # temporary redirect failure must not abort other result cards.
            resolved = raw
        finally:
            if response is not None:
                try:
                    response.dispose()
                except Exception:
                    pass
        cache[raw] = resolved
        return resolved

    return resolve


def _is_google_goto_href(value: str) -> bool:
    parsed = urllib.parse.urlparse(str(value or "").strip())
    host = (parsed.hostname or "").lower()
    return parsed.path == "/goto" and (not host or host.endswith("google.com"))


def _search_results_from_raw(
    raw: list[dict[str, Any]],
    *,
    query: str,
    source: str,
    max_results: int,
    personal_profiles_only: bool = True,
) -> list[SearchResult]:
    results: list[SearchResult] = []
    seen: set[str] = set()
    for item in raw:
        href = _unwrap_search_href(str(item.get("href", "")))
        canonical = normalize_linkedin_url(href)
        key = canonical or href.split("#", 1)[0]
        if personal_profiles_only and not canonical:
            continue
        if not key or key in seen:
            continue
        seen.add(key)
        results.append(
            SearchResult(
                title=str(item.get("title", "")),
                body=str(item.get("body", "")),
                href=href,
                source=source,
                query=query,
            )
        )
        if len(results) >= max_results:
            break
    return results


def _unwrap_search_href(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlparse(raw)
    host = (parsed.hostname or "").lower()
    query = urllib.parse.parse_qs(parsed.query)
    if (not host or host.endswith("google.com")) and parsed.path in {"/url", "/imgres"}:
        return (query.get("q") or query.get("url") or [raw])[0]
    if host.endswith("duckduckgo.com") and query.get("uddg"):
        return query["uddg"][0]
    if host.endswith("bing.com") and query.get("u"):
        encoded = query["u"][0]
        if encoded.startswith("a1"):
            try:
                payload = encoded[2:] + "=" * (-len(encoded[2:]) % 4)
                return base64.urlsafe_b64decode(payload).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                return raw
        if encoded.startswith(("http://", "https://")):
            return encoded
    return raw


def _challenge_page(html: str) -> bool:
    text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True).lower()
    markers = (
        "one last step",
        "please solve the challenge",
        "verifying you're not a bot",
        "verify you are human",
        "unexpected error. please try again",
        "support email address includes an anonymized error code",
        "our systems have detected unusual traffic",
        "automated queries",
        "recaptcha",
        "unfortunately, bots use duckduckgo too",
        "select all squares containing a duck",
        "complete the following challenge to confirm this search was made by a human",
        "unfortunately, bots use duckduckgo too",
        "select all squares containing a duck",
    )
    return any(marker in text for marker in markers)


def _google_forbidden_page(html: str) -> bool:
    """Recognize Google's plain 403 page, which has no CAPTCHA to complete."""
    text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True).lower()
    return (
        ("403" in text or "forbidden" in text)
        and ("does not have permission" in text or "permission to get url" in text)
    )


def _google_ip_mismatch(html: str) -> bool:
    """Detect Google's unsolvable-in-session public-IP mismatch challenge."""
    text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True).lower()
    return "ip address:" in text and (
        "≠" in text
        or "does not match" in text
        or "doesn't match" in text
        or "different ip" in text
    )


def _looks_like_provider_challenge(error: object) -> bool:
    text = str(error or "").lower()
    return any(
        marker in text
        for marker in (
            "captcha",
            "recaptcha",
            "rate limit",
            "too many requests",
            "unusual traffic",
            "automated quer",
            "429",
            "403",
            "blocked",
            "forbidden",
        )
    )


def _looks_like_no_results(error: object) -> bool:
    text = str(error or "").lower()
    return any(
        marker in text
        for marker in (
            "no results found",
            "no results",
            "no search results",
            "nothing found",
        )
    )


def _blocked_resource_types(
    *,
    headless: bool,
    manual_challenge_seconds: int,
) -> set[str]:
    blocked = {"font", "media"}
    if headless:
        blocked.add("image")
    return blocked


def _has_next_page(html: str) -> bool:
    soup = BeautifulSoup(html, "html.parser")
    return bool(
        soup.select_one(
            "a#pnnext, a[aria-label='Next page'], a[aria-label='Next'], "
            "a.sb_pagN, a.result--more__btn"
        )
    )


def _wait_for_manual_challenge(page_obj: Any, timeout_seconds: int) -> str:
    try:
        deadline = time.monotonic() + max(1, timeout_seconds)
        html = _safe_page_content(page_obj)
        while _challenge_page(html) and time.monotonic() < deadline:
            is_closed = getattr(page_obj, "is_closed", None)
            if callable(is_closed) and is_closed():
                raise SourceError(
                    "Google verification window was closed; retry from the saved Google page",
                    disable_source=True,
                    challenge=True,
                )
            page_obj.wait_for_timeout(500)
            html = _safe_page_content(page_obj)
        return html
    except SourceError:
        raise
    except Exception as exc:
        message = str(exc).lower()
        if "target page" in message or "target closed" in message or "browser has been closed" in message:
            raise SourceError(
                "Google verification window was closed; retry from the saved Google page",
                disable_source=True,
                challenge=True,
            ) from exc
        raise


def _safe_page_content(page_obj: Any, *, retries: int = 3, wait_ms: int = 600) -> str:
    """Return page HTML, retrying if Playwright raises a mid-navigation error."""
    for attempt in range(retries):
        try:
            return page_obj.content()
        except Exception as exc:
            msg = str(exc).lower()
            if "navigating" in msg or "detached" in msg or "target closed" in msg:
                if attempt < retries - 1:
                    page_obj.wait_for_timeout(wait_ms)
                    try:
                        page_obj.wait_for_load_state("domcontentloaded", timeout=15000)
                    except Exception:
                        pass
                    continue
            raise
    return page_obj.content()
