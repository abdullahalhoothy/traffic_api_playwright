"""The headless Chromium every worker process keeps open (traffic and place search)."""

from playwright.async_api import Browser, Playwright, ProxySettings

from config import PROXY_BYPASS, PROXY_PASSWORD, PROXY_SERVER, PROXY_USERNAME

CHROMIUM_LAUNCH_ARGUMENTS = [
    "--no-sandbox",
    "--disable-gpu",
    "--disable-dev-shm-usage",
    "--disable-setuid-sandbox",
    "--disable-extensions",
    "--no-first-run",
    "--disable-sync",
    "--disable-default-apps",
    "--hide-scrollbars",
    "--disable-infobars",
    "--mute-audio",
    "--disable-logging",
]


async def launch_worker_browser(playwright: Playwright) -> Browser:
    proxy_settings = None
    if PROXY_SERVER:
        proxy_settings = ProxySettings(
            server=PROXY_SERVER,
            bypass=PROXY_BYPASS,
            username=PROXY_USERNAME,
            password=PROXY_PASSWORD,
        )
    return await playwright.chromium.launch(
        headless=True,
        chromium_sandbox=False,
        args=CHROMIUM_LAUNCH_ARGUMENTS,
        proxy=proxy_settings,
    )
