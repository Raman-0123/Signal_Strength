import pytest

from speedy_scraper import runtime
from speedy_scraper.sources import SourceError, _launch_with_fallback, build_sources


@pytest.fixture(autouse=True)
def local_environment(monkeypatch):
    for key in (
        "SPEEDY_HEADLESS", "STREAMLIT_SHARING_MODE", "STREAMLIT_CLOUD",
        "CODESPACES", "RENDER", "DISPLAY", "WAYLAND_DISPLAY",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(runtime.sys, "platform", "darwin")


@pytest.mark.parametrize("key", ["SPEEDY_HEADLESS", "CODESPACES", "RENDER", "STREAMLIT_CLOUD"])
def test_hosted_workers_require_headless(monkeypatch, key):
    monkeypatch.setenv(key, "true")
    assert runtime.requires_headless()


def test_local_desktop_and_displayless_linux(monkeypatch):
    assert not runtime.requires_headless()
    monkeypatch.setattr(runtime.sys, "platform", "linux")
    assert runtime.requires_headless()
    monkeypatch.setenv("DISPLAY", ":99")
    assert not runtime.requires_headless()


def test_hosted_launch_overrides_saved_visible_browser_setting(monkeypatch):
    monkeypatch.setenv("CODESPACES", "true")
    options = {"headless": False}
    result = _launch_with_fallback(lambda **kw: kw, options=options, channel=None)
    assert result["headless"] is True
    assert options == {"headless": False}


def test_missing_channel_and_bundle_fall_back_to_system_chromium(monkeypatch):
    monkeypatch.setattr("speedy_scraper.sources._system_chromium_path", lambda: "/usr/bin/chromium")
    calls = []

    def launch(**options):
        calls.append(options)
        if options.get("executable_path"):
            return "launched"
        raise RuntimeError("Executable doesn't exist")

    assert _launch_with_fallback(
        launch, options={"headless": True, "channel": "chrome"}, channel="chrome"
    ) == "launched"
    assert len(calls) == 3
    assert "channel" not in calls[-1]


@pytest.mark.parametrize("message", [
    "Executable doesn't exist at /cache/chromium/chrome",
    "error while loading shared libraries: libatk-1.0.so.0",
])
@pytest.mark.parametrize("provider", ["google_browser", "google_ai_mode"])
def test_install_failure_is_not_a_challenge(monkeypatch, message, provider):
    monkeypatch.setattr("speedy_scraper.sources._system_chromium_path", lambda: None)

    def launch(**_options):
        raise RuntimeError(message)

    source = build_sources([provider])[0]
    monkeypatch.setattr(source, "_ensure_page", lambda _headless: _launch_with_fallback(
        launch, options={"headless": True}, channel=None,
    ))
    with pytest.raises(SourceError, match="install --with-deps chromium") as caught:
        source.search("test", max_results=1)
    assert caught.value.disable_source
    assert not caught.value.challenge
