#!/usr/bin/python3
# -*- coding: utf-8 -*-

"""Search Google Maps by text near a point and read the places it lists.

Used by the salesman location review page (``mode=scrape``): the salesman sees
the same results Google Maps shows and taps one, and we keep its coordinates.

Each place-search browser opens Google Maps once and keeps that page. Later
searches change the search inside that page (Google Maps is a single-page app),
instead of opening Google Maps again for every store. See GoogleMapsSearchSession.
"""

import math
import re
import time
from typing import Any
from urllib.parse import quote_plus

from playwright.async_api import Browser, BrowserContext, Locator, Page, Request, ViewportSize
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from config import logger
from models import GoogleMapsPlaceResult, PlaceSearchJobReport, GoogleMapsPlaceSearchRequest
from playwright_traffic_analysis import USER_AGENT, sec

# The place pin itself, carried in the data= segment of every Google Maps place URL.
GOOGLE_MAPS_PLACE_COORDINATES_PATTERN = re.compile(
    r"!3d(-?\d+(?:\.\d+)?)!4d(-?\d+(?:\.\d+)?)"
)
RESULTS_FEED_SELECTOR = 'div[role="feed"]'
RESULT_PLACE_LINK_SELECTOR = "a.hfpxzc"
SINGLE_PLACE_HEADING_SELECTOR = "h1.DUwDvf"
SINGLE_PLACE_ADDRESS_SELECTOR = 'button[data-item-id="address"]'
# Google's cookie page (shown to EU visitors) before Maps; either button lets Maps load.
GOOGLE_CONSENT_PAGE_PREFIX = "https://consent.google.com"
GOOGLE_CONSENT_BUTTON_NAME_PATTERN = re.compile(r"Accept all|Reject all|قبول الكل|رفض الكل", re.IGNORECASE)
GOOGLE_CONSENT_CLICK_SECONDS = 5
# How long Google Maps gets to show results before the search counts as "nothing found".
RESULTS_WAIT_SECONDS = 8
# Pause after each scroll of the results list, so Google can append the next batch.
RESULTS_SCROLL_PAUSE_MILLISECONDS = 800
# Google draws its icons with private-use font glyphs; they are not part of any text we keep.
PRIVATE_USE_ICON_GLYPHS_PATTERN = re.compile(r"[\uE000-\uF8FF]")

# Reads name, link and address of the first max_results cards in one round trip.
# The address is the last "·"-separated part of the first card line that holds a "·"
# (Google prints "Category · Address" there); "" when the card shows no address.
# Phone numbers sit on the same kind of line ("Category · 012 664 9605") and are skipped.
READ_RESULT_CARDS_SCRIPT = """
(placeLinks, maxResults) => {
  const privateUseIcons = /[\\uE000-\\uF8FF]/g;
  const phoneNumber = /^[+\\d][\\d\\s-]{6,}$/;
  const resultCards = [];
  for (const placeLink of placeLinks.slice(0, maxResults)) {
    const resultCard = placeLink.parentElement;
    const cardLines = resultCard.innerText.split('\\n');
    let address = '';
    for (const cardLine of cardLines.slice(1)) {
      const cardLineParts = cardLine.replace(privateUseIcons, '').split('·');
      const lastCardLinePart = cardLineParts[cardLineParts.length - 1].trim();
      if (cardLineParts.length > 1 && lastCardLinePart && !phoneNumber.test(lastCardLinePart)) {
        address = lastCardLinePart;
        break;
      }
    }
    resultCards.push({
      name: placeLink.getAttribute('aria-label'),
      google_maps_url: placeLink.href,
      address: address,
    });
  }
  return resultCards;
}
"""



PAGE_LOAD_SECONDS = 15
# Runs a new search inside the open Google Maps page: Google Maps follows its own URL
# history like the back button, so pushing a search URL re-runs the search without a
# page load. Typing into the search box is not used: on Enter Google jumps straight to
# its single best guess, while the search URL lists every match (as the salesman sees).
OPEN_SEARCH_URL_IN_PAGE_SCRIPT = """
(searchUrl) => {
  history.pushState({}, '', searchUrl);
  dispatchEvent(new PopStateEvent('popstate', { state: {} }));
}
"""
# Before a new in-page search, the results already on the page are tagged, so the search
# waits only for untagged (new) ones. Google draws a new list for every new search.
PREVIOUS_RESULTS_ATTRIBUTE = "data-previous-search"
TAG_PREVIOUS_RESULTS_SCRIPT = f"""
() => {{
  for (const element of document.querySelectorAll('{RESULTS_FEED_SELECTOR}, {SINGLE_PLACE_HEADING_SELECTOR}')) {{
    element.setAttribute('{PREVIOUS_RESULTS_ATTRIBUTE}', '1');
  }}
}}
"""
NEW_RESULTS_FEED_SELECTOR = f"{RESULTS_FEED_SELECTOR}:not([{PREVIOUS_RESULTS_ATTRIBUTE}])"
NEW_SINGLE_PLACE_HEADING_SELECTOR = f"{SINGLE_PLACE_HEADING_SELECTOR}:not([{PREVIOUS_RESULTS_ATTRIBUTE}])"
# A single-place answer is ready once the address bar carries a pin it did not carry before.
NEW_PLACE_PIN_IN_URL_SCRIPT = """
(previousPageUrl) => location.href !== previousPageUrl && /!3d-?\\d/.test(location.href)
"""
# Google Maps does not re-run the text it is already showing (it only moves the map),
# so the same text again is answered from the last search when it is this close to it,
# and by opening Google Maps again when it is further.
SAME_TEXT_REUSE_DISTANCE_KILOMETRES = 2
# Open Google Maps again after this many searches on one page, so its memory stays bounded.
PAGE_RELOAD_AFTER_SEARCHES = 300
GOOGLE_HOST_URL_PATTERN = re.compile(
    r"^https?://([^/:]*\.)?(google\.[a-z.]+|gstatic\.com|googleapis\.com|ggpht\.com|googleusercontent\.com)[/:]"
)
EARTH_RADIUS_KILOMETRES = 6371.0


class GoogleMapsCaptchaError(RuntimeError):
    """Google answered with its /sorry/ captcha page instead of Google Maps."""


def build_google_maps_search_url(request: GoogleMapsPlaceSearchRequest) -> str:
    # quote_plus also escapes "/": store names like "X للتجاره/ الجموم" otherwise split the
    # URL path and Google searches only the part before the slash, losing the area.
    return (
        f"https://www.google.com/maps/search/{quote_plus(request.query)}"
        f"/@{request.lat},{request.lng},{request.zoom}z?hl={request.language}"
    )


def parse_google_maps_place_coordinates(google_maps_url: str) -> tuple[float, float]:
    coordinates_match = GOOGLE_MAPS_PLACE_COORDINATES_PATTERN.search(google_maps_url)
    if coordinates_match is None:
        raise ValueError(f"Google Maps place URL carries no !3d!4d pin: {google_maps_url}")
    return float(coordinates_match.group(1)), float(coordinates_match.group(2))


def distance_kilometres(
    first_lat: float, first_lng: float, second_lat: float, second_lng: float
) -> float:
    first_lat_radians = math.radians(first_lat)
    second_lat_radians = math.radians(second_lat)
    lat_difference_radians = math.radians(second_lat - first_lat)
    lng_difference_radians = math.radians(second_lng - first_lng)
    haversine = (
        math.sin(lat_difference_radians / 2) ** 2
        + math.cos(first_lat_radians)
        * math.cos(second_lat_radians)
        * math.sin(lng_difference_radians / 2) ** 2
    )
    return 2 * EARTH_RADIUS_KILOMETRES * math.asin(math.sqrt(haversine))


async def read_results_feed_places(
    page: Page, results_feed: Locator, max_results: int
) -> list[GoogleMapsPlaceResult]:
    place_links = results_feed.locator(RESULT_PLACE_LINK_SELECTOR)
    loaded_place_count = await place_links.count()
    previous_loaded_place_count = -1
    # Scroll until enough places are loaded or Google stops adding more.
    while (
        loaded_place_count < max_results
        and loaded_place_count != previous_loaded_place_count
    ):
        previous_loaded_place_count = loaded_place_count
        await results_feed.evaluate("feed => feed.scrollBy(0, feed.scrollHeight)")
        await page.wait_for_timeout(RESULTS_SCROLL_PAUSE_MILLISECONDS)
        loaded_place_count = await place_links.count()

    result_cards: list[dict[str, Any]] = await place_links.evaluate_all(
        READ_RESULT_CARDS_SCRIPT, max_results
    )
    places: list[GoogleMapsPlaceResult] = []
    for result_card in result_cards:
        place_lat, place_lng = parse_google_maps_place_coordinates(
            result_card["google_maps_url"]
        )
        places.append(
            GoogleMapsPlaceResult(
                name=result_card["name"],
                address=result_card["address"],
                lat=place_lat,
                lng=place_lng,
                google_maps_url=result_card["google_maps_url"],
            )
        )
    return places


async def read_single_place(
    page: Page, place_heading: Locator, page_url_before_search: str
) -> GoogleMapsPlaceResult:
    # Google rewrites the URL to carry the pin once the place has loaded. The URL must
    # differ from the one before the search: it may still show the previous place's pin.
    await page.wait_for_function(
        NEW_PLACE_PIN_IN_URL_SCRIPT,
        arg=page_url_before_search,
        timeout=sec(RESULTS_WAIT_SECONDS),
    )
    place_lat, place_lng = parse_google_maps_place_coordinates(page.url)
    place_name = await place_heading.inner_text()
    address_button = page.locator(SINGLE_PLACE_ADDRESS_SELECTOR)
    place_address = ""
    if await address_button.count() > 0:
        address_button_text = await address_button.first.inner_text()
        place_address = PRIVATE_USE_ICON_GLYPHS_PATTERN.sub("", address_button_text).strip()
    return GoogleMapsPlaceResult(
        name=place_name.strip(),
        address=place_address,
        lat=place_lat,
        lng=place_lng,
        google_maps_url=page.url,
    )


class GoogleMapsSearchSession:
    """The one Google Maps page a place-search worker keeps open for all its searches.

    Google Maps is opened by URL only for the worker's first search, after a failure,
    when the language changes, every PAGE_RELOAD_AFTER_SEARCHES searches, or for the
    previous text again far from where it was searched. Every other search runs inside
    the open page. The previous text again near the same spot is answered from memory
    without asking Google. ``current_job_report`` counts what the latest search cost.
    """

    def __init__(self, browser: Browser, worker_name: str):
        self.browser = browser
        self.worker_name = worker_name
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self.page_language = ""
        self.searches_since_page_load = 0
        self.last_search_request: GoogleMapsPlaceSearchRequest | None = None
        self.last_search_places: list[GoogleMapsPlaceResult] = []
        self.google_request_count = 0
        self.current_job_report = PlaceSearchJobReport(worker_name=worker_name)

    def count_google_request(self, request: Request) -> None:
        if GOOGLE_HOST_URL_PATTERN.match(request.url):
            self.google_request_count += 1

    async def discard_page(self) -> None:
        """Forget the page after a failed search; the next search opens Google Maps again."""
        page = self.page
        self.page = None
        self.last_search_request = None
        if page is not None and not page.is_closed():
            await page.close()

    def repeats_last_search(self, request: GoogleMapsPlaceSearchRequest) -> bool:
        return (
            self.last_search_request is not None
            and self.last_search_request.query == request.query
            and self.last_search_request.max_results == request.max_results
        )

    def find_page_load_reason(self, request: GoogleMapsPlaceSearchRequest) -> str:
        """Why this search must open Google Maps by URL; "" when it can run in the open page."""
        if self.page is None:
            return "no page open yet"
        if self.page_language != request.language:
            return f"language {self.page_language} -> {request.language}"
        if self.searches_since_page_load >= PAGE_RELOAD_AFTER_SEARCHES:
            return f"{self.searches_since_page_load} searches on this page"
        if self.repeats_last_search(request):
            distance_from_last_search = distance_kilometres(
                self.last_search_request.lat,
                self.last_search_request.lng,
                request.lat,
                request.lng,
            )
            if distance_from_last_search > SAME_TEXT_REUSE_DISTANCE_KILOMETRES:
                return f"same text {distance_from_last_search:.1f} km from its last search"
        return ""

    def raise_if_captcha(self, page: Page) -> None:
        if "/sorry/" in page.url:
            self.current_job_report.captchas = 1
            raise GoogleMapsCaptchaError("Google Maps answered with a captcha (/sorry/) page")

    async def search(self, request: GoogleMapsPlaceSearchRequest) -> list[GoogleMapsPlaceResult]:
        """Return Google's places for the request, best match first."""
        self.current_job_report = PlaceSearchJobReport(worker_name=self.worker_name, searches=1)
        search_started_at = time.perf_counter()
        google_request_count_before_search = self.google_request_count
        try:
            page_load_reason = self.find_page_load_reason(request)
            if page_load_reason:
                logger.info(f"{self.worker_name}: opening Google Maps ({page_load_reason})")
                return await self.open_google_maps_with_search(request)
            if self.repeats_last_search(request):
                self.current_job_report.answered_from_last_search = 1
                return self.last_search_places
            return await self.search_in_open_page(request)
        finally:
            self.current_job_report.google_requests = (
                self.google_request_count - google_request_count_before_search
            )
            self.current_job_report.seconds = round(time.perf_counter() - search_started_at, 2)

    async def open_google_maps_with_search(
        self, request: GoogleMapsPlaceSearchRequest
    ) -> list[GoogleMapsPlaceResult]:
        if self.context is None:
            self.context = await self.browser.new_context(
                locale="en-US",
                viewport=ViewportSize(width=1200, height=800),
                user_agent=USER_AGENT,
            )
        if self.page is None:
            self.page = await self.context.new_page()
            self.page.on("request", self.count_google_request)
        page = self.page
        self.current_job_report.page_loads = 1
        await page.goto(
            build_google_maps_search_url(request),
            wait_until="domcontentloaded",
            timeout=sec(PAGE_LOAD_SECONDS),
        )
        # Google's cookie page (EU visitors only); either button lets Maps load.
        if page.url.startswith(GOOGLE_CONSENT_PAGE_PREFIX):
            await page.get_by_role("button", name=GOOGLE_CONSENT_BUTTON_NAME_PATTERN).first.click(
                timeout=sec(GOOGLE_CONSENT_CLICK_SECONDS)
            )
            await page.wait_for_url(re.compile(r"^https://www\.google\.com/maps"), timeout=sec(PAGE_LOAD_SECONDS))
        self.raise_if_captcha(page)
        self.page_language = request.language
        self.searches_since_page_load = 0
        return await self.read_search_results(
            request, RESULTS_FEED_SELECTOR, SINGLE_PLACE_HEADING_SELECTOR, ""
        )

    async def search_in_open_page(
        self, request: GoogleMapsPlaceSearchRequest
    ) -> list[GoogleMapsPlaceResult]:
        page = self.page
        page_url_before_search = page.url
        await page.evaluate(TAG_PREVIOUS_RESULTS_SCRIPT)
        await page.evaluate(OPEN_SEARCH_URL_IN_PAGE_SCRIPT, build_google_maps_search_url(request))
        self.current_job_report.in_page_searches = 1
        return await self.read_search_results(
            request,
            NEW_RESULTS_FEED_SELECTOR,
            NEW_SINGLE_PLACE_HEADING_SELECTOR,
            page_url_before_search,
        )

    async def read_search_results(
        self,
        request: GoogleMapsPlaceSearchRequest,
        results_feed_selector: str,
        single_place_heading_selector: str,
        page_url_before_search: str,
    ) -> list[GoogleMapsPlaceResult]:
        """Google answers with a results list, or, when one place clearly matches,
        with that place's page; both are read. Neither appearing means nothing found."""
        page = self.page
        results_feed = page.locator(results_feed_selector).first
        single_place_heading = page.locator(single_place_heading_selector).first
        places: list[GoogleMapsPlaceResult] = []
        try:
            await results_feed.or_(single_place_heading).first.wait_for(
                timeout=sec(RESULTS_WAIT_SECONDS)
            )
        except PlaywrightTimeoutError:
            self.raise_if_captcha(page)
            logger.info(f"{self.worker_name}: Google Maps found no places for '{request.query}'")
        else:
            if await results_feed.count() > 0:
                places = await read_results_feed_places(page, results_feed, request.max_results)
            else:
                places.append(
                    await read_single_place(page, single_place_heading, page_url_before_search)
                )
        self.searches_since_page_load += 1
        self.last_search_request = request
        self.last_search_places = places
        return places
