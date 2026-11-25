import sys
from types import SimpleNamespace

import pytest

from speedy_scraper.sources import (
    DdgsSource,
    SourceError,
    _blocked_resource_types,
    _browser_href_resolver,
    _BrowserRuntime,
    _challenge_page,
    _google_forbidden_page,
    _google_ip_mismatch,
    _parse_search_html,
    _wait_for_manual_challenge,
    build_sources,
    configure_google_challenge_wait,
)


def test_ddgs_provider_block_is_classified_as_challenge(monkeypatch):
    class BlockedDDGS:
        def __init__(self, **_options):
            pass

        def text(self, _query, **_options):
            raise RuntimeError("429 Too Many Requests: captcha required")

    monkeypatch.setitem(sys.modules, "ddgs", SimpleNamespace(DDGS=BlockedDDGS))
    source = DdgsSource(backends=("brave",))

    with pytest.raises(SourceError) as caught:
        source.search("site:linkedin.com/in CTO", max_results=10)

    assert caught.value.challenge is True
    assert caught.value.disable_source is True


def test_ddgs_no_results_are_not_recorded_as_provider_errors(monkeypatch):
    class EmptyDDGS:
        def __init__(self, **_options):
            pass

        def text(self, _query, **_options):
            raise RuntimeError("No results found.")

    monkeypatch.setitem(sys.modules, "ddgs", SimpleNamespace(DDGS=EmptyDDGS))
    source = DdgsSource(backends=("brave", "yahoo"))

    assert source.search("site:linkedin.com/in \"Example Bank\" CTO", max_results=10) == []


def test_ddgs_page_search_uses_yahoo_first_and_forwards_page(monkeypatch):
    calls = []

    class PagedDDGS:
        def __init__(self, **_options):
            pass

        def text(self, query, **options):
            calls.append((query, options))
            return [
                {
                    "title": "Asha Rao - CTO - Razorpay | LinkedIn",
                    "body": "Location: Bengaluru",
                    "href": "https://www.linkedin.com/in/asha-rao/",
                }
            ]

    monkeypatch.setitem(sys.modules, "ddgs", SimpleNamespace(DDGS=PagedDDGS))
    source = DdgsSource()

    page = source.search_page("site:linkedin.com/in CTO", page=2, max_results=1)

    assert source.backends[0] == "yahoo"
    assert calls[0][1]["backend"] == "yahoo"
    assert calls[0][1]["page"] == 2
    assert calls[0][1]["region"] == "wt-wt"
    assert page.page == 2
    assert page.has_next is True


def test_ddgs_relaxes_site_filter_and_title_operator_before_search(monkeypatch):
    calls = []

    class PortableQueryDDGS:
        def __init__(self, **_options):
            pass

        def text(self, query, **_options):
            calls.append(query)
            if "intitle:" in query:
                return []
            return [
                {
                    "title": "Brendan Lee - Global CIO | LinkedIn",
                    "body": "Location: Singapore · Title: Global CIO · Company: Dyson",
                    "href": "https://www.linkedin.com/in/brendan-lee/",
                }
            ]

    monkeypatch.setitem(sys.modules, "ddgs", SimpleNamespace(DDGS=PortableQueryDDGS))
    source = DdgsSource(backends=("duckduckgo",))
    original = 'site:linkedin.com/in intitle:"CIO" "Singapore"'

    results = source.search(original, max_results=10)

    assert calls == ['LinkedIn "CIO" "Singapore"']
    assert [result.href for result in results] == [
        "https://www.linkedin.com/in/brendan-lee/"
    ]
    assert results[0].query == original


def test_browser_html_parser_extracts_linkedin_cards():
    html = """
    <html><body>
      <li class="b_algo">
        <a href="https://www.linkedin.com/in/asha-rao/?trk=abc">Asha Rao - CTO - Razorpay | LinkedIn</a>
        <p>Location: Bengaluru · payments fintech platform.</p>
      </li>
    </body></html>
    """
    results = _parse_search_html(html, query="q", source="bing_browser", max_results=10)
    assert len(results) == 1
    assert results[0].href.startswith("https://www.linkedin.com/in/asha-rao/")
    assert "Bengaluru" in results[0].body


def test_source_factory_includes_free_browser_sources():
    names = [
        source.name
        for source in build_sources(
            ["google_browser", "ddgs", "bing_browser", "duckduckgo_browser"]
        )
    ]
    assert names == [
        "google_browser",
        "ddgs",
        "bing_browser",
        "duckduckgo_browser",
    ]


def test_browser_html_parser_unwraps_duckduckgo_redirects():
    html = """
    <article>
      <a href="https://duckduckgo.com/l/?uddg=https%3A%2F%2Fin.linkedin.com%2Fin%2Fasha-rao%2F">
        Asha Rao - CTO - Razorpay | LinkedIn
      </a>
      <p>Location: Bengaluru</p>
    </article>
    """

    results = _parse_search_html(html, query="q", source="fixture", max_results=10)

    assert [result.href for result in results] == ["https://in.linkedin.com/in/asha-rao/"]


def test_fallback_anchor_parser_includes_the_anchor_itself():
    html = '<a href="https://www.linkedin.com/in/asha-rao/">Asha Rao - CTO</a>'

    results = _parse_search_html(html, query="q", source="fixture", max_results=10)

    assert len(results) == 1


def test_google_html_parser_extracts_current_result_cards():
    html = """
    <div class="MjjYud"><a href="/url?q=https%3A%2F%2Fwww.linkedin.com%2Fin%2Fasha-rao%2F">
      <h3>Asha Rao - CTO - Razorpay | LinkedIn</h3></a>
      <div class="VwiC3b">Location: Bengaluru · payments</div>
    </div><a id="pnnext" href="/search?q=x&amp;start=10">Next</a>
    """

    results = _parse_search_html(
        html,
        query="q",
        source="google_browser",
        max_results=10,
        result_selectors=("div.MjjYud",),
    )

    assert len(results) == 1
    assert results[0].href == "https://www.linkedin.com/in/asha-rao/"


def test_google_html_parser_resolves_opaque_goto_result_links():
    html = """
    <div class="tF2Cxc">
      <a jsname="UWckNb" href="/goto?url=opaque-token">
        <h3>Hari Mohan - Experienced Customer Success Leader</h3>
      </a>
      <div class="YrbPuc">
        <span>Mumbai, Maharashtra, India</span><span aria-hidden="true">·</span>
        <span>Director, Customer Success</span><span aria-hidden="true">·</span>
        <span>Accops</span>
      </div>
      <div class="VwiC3b">Mumbai, Maharashtra, India · Director, Customer Success · Accops</div>
      <a href="/goto?url=read-more-token">Read more</a>
    </div>
    """

    results = _parse_search_html(
        html,
        query="q",
        source="google_browser",
        max_results=10,
        result_selectors=("div.tF2Cxc",),
        href_resolver=lambda href: (
            "https://in.linkedin.com/in/hari-mohan/"
            if href == "/goto?url=opaque-token"
            else href
        ),
    )

    assert len(results) == 1
    assert results[0].href == "https://in.linkedin.com/in/hari-mohan/"
    assert results[0].title == "Hari Mohan - Experienced Customer Success Leader"
    assert "Mumbai, Maharashtra, India" in results[0].body
    assert "Company: Accops" in results[0].body


def test_google_browser_href_resolver_follows_goto_without_visiting_linkedin():
    class FakeResponse:
        headers = {"location": "https://in.linkedin.com/in/jitendra-mangave"}

        def __init__(self):
            self.disposed = False

        def dispose(self):
            self.disposed = True

    class FakeRequest:
        def __init__(self):
            self.calls = []
            self.response = FakeResponse()

        def get(self, url, **options):
            self.calls.append((url, options))
            return self.response

    request = FakeRequest()
    page = SimpleNamespace(
        url="https://www.google.com/search?q=cto",
        context=SimpleNamespace(request=request),
    )
    resolver = _browser_href_resolver(page, source="google_browser")

    assert resolver is not None
    assert resolver("/goto?url=opaque") == "https://in.linkedin.com/in/jitendra-mangave"
    assert request.calls == [
        (
            "https://www.google.com/goto?url=opaque",
            {
                "max_redirects": 0,
                "fail_on_status_code": False,
                "timeout": 10000,
            },
        )
    ]
    assert request.response.disposed is True


def test_google_source_factory_requires_explicit_manual_wait_configuration():
    source = build_sources(["google_browser"])[0]

    assert source.manual_challenge_seconds == 0
    assert _challenge_page("Our systems have detected unusual traffic from your network")


def test_manual_google_recovery_keeps_captcha_images_enabled():
    source = build_sources(["google_browser"])[0]
    configure_google_challenge_wait([source], 120)

    assert source.manual_challenge_seconds == 120
    assert "image" not in _blocked_resource_types(
        headless=False,
        manual_challenge_seconds=source.manual_challenge_seconds,
    )
    assert "image" in _blocked_resource_types(
        headless=True,
        manual_challenge_seconds=source.manual_challenge_seconds,
    )


def test_manual_google_recovery_reports_a_closed_browser_as_recoverable():
    class ClosedChallengePage:
        def content(self):
            return "Our systems have detected unusual traffic from your network"

        def is_closed(self):
            return True

    with pytest.raises(SourceError, match="verification window was closed") as caught:
        _wait_for_manual_challenge(ClosedChallengePage(), 60)

    assert caught.value.challenge is True
    assert caught.value.disable_source is True


def test_google_challenge_wait_accepts_a_live_status_callback():
    events = []
    source = build_sources(["google_browser"])[0]
    callback = lambda *values: events.append(values)

    configure_google_challenge_wait([source], 60, challenge_callback=callback)
    source.challenge_callback("google_browser", "query", 4, 60)

    assert events == [("google_browser", "query", 4, 60)]


def test_duckduckgo_challenge_is_detected():
    assert _challenge_page(
        "Unfortunately, bots use DuckDuckGo too. Select all squares containing a duck."
    )


def test_plain_google_403_is_not_treated_as_a_captcha():
    html = """
    <html><body><b>403.</b> That’s an error. Your client does not have permission
    to get URL /search from this server.</body></html>
    """

    assert _google_forbidden_page(html)
    assert not _challenge_page(html)


def test_google_public_ip_mismatch_is_detected_without_waiting_for_captcha():
    html = """
    <html><body>
      Our systems have detected unusual traffic from your computer network.
      IP address: 185.177.124.225 ≠ 181.214.131.53
    </body></html>
    """

    assert _challenge_page(html)
    assert _google_ip_mismatch(html)


def test_visible_browser_never_blocks_challenge_images():
    assert "image" not in _blocked_resource_types(
        headless=False,
        manual_challenge_seconds=0,
    )


def test_browser_runtime_reuses_one_browser_driver():
    class FakeBrowser:
        def is_connected(self):
            return True

        def close(self):
            return None

    class FakeChromium:
        def __init__(self):
            self.launches = 0

        def launch(self, **_options):
            self.launches += 1
            return FakeBrowser()

    class FakePlaywright:
        def __init__(self):
            self.chromium = FakeChromium()

        def stop(self):
            return None

    runtime = _BrowserRuntime()
    runtime._playwright = FakePlaywright()

    first = runtime.browser(headless=False, channel=None, args=[])
    second = runtime.browser(headless=False, channel=None, args=[])

    assert first is second
    assert runtime._playwright.chromium.launches == 1
    runtime.close()


def test_google_first_page_submits_query_through_search_box():
    class FakeQueryBox:
        def __init__(self):
            self.value = ""
            self.keys = []

        @property
        def first(self):
            return self

        def wait_for(self, **_options):
            return None

        def fill(self, value):
            self.value = value

        def click(self):
            return None

        def press(self, key):
            self.keys.append(key)

    class FakePage:
        def __init__(self):
            self.url = "about:blank"
            self.visited = []
            self.query_box = FakeQueryBox()

        def goto(self, url, **_options):
            self.url = url
            self.visited.append(url)

        def locator(self, _selector):
            return self.query_box

        def wait_for_load_state(self, *_args, **_options):
            return None

    source = build_sources(["google_browser"])[0]
    page = FakePage()

    source._navigate(
        page,
        url="https://www.google.com/search?q=ignored",
        query='site:linkedin.com/in "CTO" Razorpay Bengaluru',
        page=1,
    )

    assert page.visited == ["https://www.google.com/?hl=en"]
    assert page.query_box.value == 'site:linkedin.com/in "CTO" Razorpay Bengaluru'
    assert page.query_box.keys == ["Enter"]


def test_portable_query_collapses_synonym_groups_and_site_filters():
    from speedy_scraper.sources import portable_query

    query = 'site:sg.linkedin.com/in "Grab" ("Head of Events" OR "Events Lead") "Singapore" -"jobs"'

    assert portable_query(query) == 'LinkedIn "Grab" "Head of Events" "Singapore" -"jobs"'


def test_google_source_takes_randomised_cooldown_breaks():
    class FakePage:
        def __init__(self):
            self.waits = []

        def wait_for_timeout(self, ms):
            self.waits.append(ms)

    source = build_sources(["google_browser"])[0]
    source.request_interval_seconds = 0
    source.request_jitter_seconds = 0
    source.cooldown_every = (2, 2)
    source.cooldown_seconds = (50, 50)
    source._requests_until_cooldown = 2
    page = FakePage()

    for _ in range(4):
        source._wait_for_request_slot(page)

    assert len(page.waits) == 1
    assert page.waits[0] >= 49_000


def test_parse_ai_mode_answer_extracts_linked_profiles_and_named_people():
    from speedy_scraper.sources import ai_mode_reply_text, parse_ai_mode_answer

    text = "\n".join([
        "AI Mode",
        "AI Mode reply for profound marketing leaders",
        "Profound recently announced its APAC headquarters in Singapore.",
        "Technology & Digital: VP of Engineering, Head of Cloud",
        "Connection Request Note (Under 300 characters)",
        "Hannah Hughes – Chief Marketing Officer (Global) | View profile on LinkedIn",
        "Fiona Erickson – Organic Acquisition Team Lead | View profile",
        "**Marla Davies**: Head of Content & Customer Advocacy",
        "Clear Exit Criteria: Define what success looks like.",
        "AI can make mistakes, so double-check responses",
        "Jane Sidebar – Head of Marketing at Other Co",
    ])
    html = (
        "<div><ul><li>Dylan Babbs – Co-founder "
        "<a href='https://www.google.com/url?q=https://www.linkedin.com/in/dylanbabbs/'>"
        "Dylan Babbs - Co-founder - Profound</a></li></ul></div>"
    )

    results, people = parse_ai_mode_answer(
        html, text + "\nDylan Babbs – Co-founder", query="q", source="google_ai_mode"
    )

    assert [result.href for result in results] == ["https://www.linkedin.com/in/dylanbabbs/"]
    assert [(person.name, person.title) for person in people] == [
        ("Hannah Hughes", "Chief Marketing Officer (Global)"),
        ("Fiona Erickson", "Organic Acquisition Team Lead"),
        ("Marla Davies", "Head of Content & Customer Advocacy"),
    ]
    assert "Jane Sidebar" not in ai_mode_reply_text(text)


def test_google_ai_mode_is_a_registered_source():
    from speedy_scraper.sources import GoogleAiModeSource, build_sources

    (source,) = build_sources(["google_ai_mode"])
    assert isinstance(source, GoogleAiModeSource)
    assert source.name == "google_ai_mode"
