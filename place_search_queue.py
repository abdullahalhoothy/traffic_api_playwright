"""Main-process side of Google Maps place search: one queue, a result cache and usage counts.

Every place search goes through PlaceSearchQueue. Searches a salesman is waiting for
("live") always run before searches asked for ahead of time ("prefetch"); the queue does
not care which salesman or dataset a search belongs to. Before a search reaches a browser
the cache is checked again, so a store searched ahead is never searched twice.

The counts answer "how often do we ask Google?" and are served by
GET /search-places/stats. They reset when the service restarts.
"""

import asyncio
import itertools
import time
from datetime import datetime, timezone

from fastapi import HTTPException
from pydantic import BaseModel

from config import (
    PLACE_SEARCH_CACHE_HOURS,
    PLACE_SEARCH_CACHE_MAX_ENTRIES,
    PLACE_SEARCH_CACHE_REUSE_DISTANCE_KILOMETRES,
    PLACE_SEARCH_EMPTY_RESULT_CACHE_MINUTES,
    PLACE_SEARCH_JOB_TIMEOUT_SECONDS,
    logger,
)
from models import (
    GoogleMapsPlaceResult,
    GoogleMapsPlaceSearchRequest,
    PlaceSearchJobReport,
    PlaceSearchPrefetchResponse,
    PlaceSearchUsage,
    PlaceSearchUsageReport,
)
from playwright_place_search import distance_kilometres
from worker_pool import WorkerPool

LIVE_SEARCH_PRIORITY = 0
PREFETCH_SEARCH_PRIORITY = 1
# Two decimals of a degree is about 1 km: the same store asked ahead twice is queued once.
QUEUED_PREFETCH_COORDINATE_DECIMALS = 2


class KeptPlaceSearch(BaseModel):
    lat: float
    lng: float
    expires_at: float
    places: list[GoogleMapsPlaceResult]


class PlaceSearchResultCache:
    """Places found per search text, each kept with the point it was searched around."""

    def __init__(self):
        self.kept_searches_by_text: dict[str, list[KeptPlaceSearch]] = {}
        self.kept_search_count = 0

    @staticmethod
    def build_search_text_key(request: GoogleMapsPlaceSearchRequest) -> str:
        return f"{request.language}|{request.max_results}|{request.zoom}|{request.query.strip()}"

    def find(self, request: GoogleMapsPlaceSearchRequest) -> list[GoogleMapsPlaceResult] | None:
        search_text_key = self.build_search_text_key(request)
        if search_text_key not in self.kept_searches_by_text:
            return None
        now = time.monotonic()
        for kept_search in self.kept_searches_by_text[search_text_key]:
            if kept_search.expires_at < now:
                continue
            distance_from_kept_search = distance_kilometres(
                kept_search.lat, kept_search.lng, request.lat, request.lng
            )
            if distance_from_kept_search <= PLACE_SEARCH_CACHE_REUSE_DISTANCE_KILOMETRES:
                return kept_search.places
        return None

    def store(self, request: GoogleMapsPlaceSearchRequest, places: list[GoogleMapsPlaceResult]) -> None:
        search_text_key = self.build_search_text_key(request)
        now = time.monotonic()
        unexpired_kept_searches = []
        if search_text_key in self.kept_searches_by_text:
            for kept_search in self.kept_searches_by_text.pop(search_text_key):
                if kept_search.expires_at >= now:
                    unexpired_kept_searches.append(kept_search)
                else:
                    self.kept_search_count -= 1
        keep_seconds = PLACE_SEARCH_CACHE_HOURS * 3600
        if not places:
            keep_seconds = PLACE_SEARCH_EMPTY_RESULT_CACHE_MINUTES * 60
        unexpired_kept_searches.append(
            KeptPlaceSearch(
                lat=request.lat,
                lng=request.lng,
                expires_at=now + keep_seconds,
                places=places,
            )
        )
        self.kept_search_count += 1
        # Re-inserted last, so the first key is always the one stored longest ago.
        self.kept_searches_by_text[search_text_key] = unexpired_kept_searches
        while self.kept_search_count > PLACE_SEARCH_CACHE_MAX_ENTRIES:
            oldest_search_text_key = next(iter(self.kept_searches_by_text))
            self.kept_search_count -= len(self.kept_searches_by_text.pop(oldest_search_text_key))


class PlaceSearchUsageTracker:
    def __init__(self):
        self.counting_since = datetime.now(timezone.utc)
        self.live_searches_received = 0
        self.live_answered_from_cache = 0
        self.prefetch_searches_received = 0
        self.prefetch_skipped_already_kept_or_queued = 0
        self.sent_to_browsers = 0
        self.total = PlaceSearchUsage()
        self.per_browser: dict[str, PlaceSearchUsage] = {}

    def record_job(self, job_report: PlaceSearchJobReport) -> None:
        if job_report.worker_name not in self.per_browser:
            self.per_browser[job_report.worker_name] = PlaceSearchUsage()
        for usage in (self.total, self.per_browser[job_report.worker_name]):
            usage.searches += job_report.searches
            usage.page_loads += job_report.page_loads
            usage.in_page_searches += job_report.in_page_searches
            usage.answered_from_last_search += job_report.answered_from_last_search
            usage.google_requests += job_report.google_requests
            usage.captchas += job_report.captchas
            usage.errors += job_report.errors


class QueuedPlaceSearch:
    """One search waiting for a browser. ``answer`` is None for a prefetch: nobody waits."""

    def __init__(
        self,
        request: GoogleMapsPlaceSearchRequest,
        answer: asyncio.Future | None,
        queued_prefetch_key: str,
    ):
        self.request = request
        self.answer = answer
        self.queued_prefetch_key = queued_prefetch_key


class PlaceSearchQueue:
    def __init__(self, worker_pool: WorkerPool, browser_count: int):
        self.worker_pool = worker_pool
        self.browser_count = browser_count
        self.cache = PlaceSearchResultCache()
        self.usage = PlaceSearchUsageTracker()
        # Items are (priority, arrival number, QueuedPlaceSearch): live first, then oldest first.
        self.waiting_searches: asyncio.PriorityQueue = asyncio.PriorityQueue()
        self.arrival_numbers = itertools.count()
        self.queued_prefetch_keys: set[str] = set()
        self.dispatcher_tasks: list[asyncio.Task] = []

    @staticmethod
    def build_queued_prefetch_key(request: GoogleMapsPlaceSearchRequest) -> str:
        return (
            f"{PlaceSearchResultCache.build_search_text_key(request)}"
            f"|{round(request.lat, QUEUED_PREFETCH_COORDINATE_DECIMALS)}"
            f"|{round(request.lng, QUEUED_PREFETCH_COORDINATE_DECIMALS)}"
        )

    def start(self) -> None:
        # One dispatcher per browser: each hands a browser its next search when it is free.
        for _browser_index in range(self.browser_count):
            self.dispatcher_tasks.append(asyncio.create_task(self.run_dispatcher()))

    def stop(self) -> None:
        for dispatcher_task in self.dispatcher_tasks:
            dispatcher_task.cancel()

    async def search_now(self, request: GoogleMapsPlaceSearchRequest) -> list[GoogleMapsPlaceResult]:
        """A salesman is waiting: answered from the cache, or next in line for a browser."""
        self.usage.live_searches_received += 1
        kept_places = self.cache.find(request)
        if kept_places is not None:
            self.usage.live_answered_from_cache += 1
            logger.info(f"🔎 live '{request.query}' answered from cache")
            return kept_places
        answer = asyncio.get_running_loop().create_future()
        self.waiting_searches.put_nowait(
            (LIVE_SEARCH_PRIORITY, next(self.arrival_numbers), QueuedPlaceSearch(request, answer, ""))
        )
        return await answer

    def queue_prefetch(self, requests: list[GoogleMapsPlaceSearchRequest]) -> PlaceSearchPrefetchResponse:
        """Queue searches to run, in order, whenever no salesman is waiting."""
        queued_count = 0
        skipped_count = 0
        for request in requests:
            self.usage.prefetch_searches_received += 1
            queued_prefetch_key = self.build_queued_prefetch_key(request)
            if queued_prefetch_key in self.queued_prefetch_keys or self.cache.find(request) is not None:
                skipped_count += 1
                continue
            self.queued_prefetch_keys.add(queued_prefetch_key)
            self.waiting_searches.put_nowait(
                (
                    PREFETCH_SEARCH_PRIORITY,
                    next(self.arrival_numbers),
                    QueuedPlaceSearch(request, None, queued_prefetch_key),
                )
            )
            queued_count += 1
        self.usage.prefetch_skipped_already_kept_or_queued += skipped_count
        logger.info(f"🔎 prefetch: {queued_count} queued, {skipped_count} already kept or queued")
        return PlaceSearchPrefetchResponse(
            queued=queued_count, skipped_already_kept_or_queued=skipped_count
        )

    async def run_dispatcher(self) -> None:
        while True:
            _priority, _arrival_number, queued_search = await self.waiting_searches.get()
            # A prefetch counts as queued until it is done, so the same store asked for
            # again while it runs is not queued twice.
            try:
                await self.run_queued_search(queued_search)
            finally:
                if queued_search.answer is None:
                    self.queued_prefetch_keys.discard(queued_search.queued_prefetch_key)

    async def run_queued_search(self, queued_search: QueuedPlaceSearch) -> None:
        request = queued_search.request
        answer = queued_search.answer
        is_prefetch = answer is None
        if not is_prefetch and answer.cancelled():
            # The salesman left (or moved to another store) before the search started.
            return
        # A search queued earlier may have found this store meanwhile.
        kept_places = self.cache.find(request)
        if kept_places is not None:
            if not is_prefetch:
                self.usage.live_answered_from_cache += 1
                answer.set_result(kept_places)
            return

        self.usage.sent_to_browsers += 1
        search_kind = "prefetch" if is_prefetch else "live"
        # A stuck browser must not hold up the queue: past the timeout the search
        # counts as failed and the next one is handed out.
        try:
            job_result = await asyncio.wait_for(
                self.worker_pool.dispatch({"search_request": request.model_dump()}),
                timeout=PLACE_SEARCH_JOB_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            job_result = {
                "ok": False,
                "error": f"no answer from the browser in {PLACE_SEARCH_JOB_TIMEOUT_SECONDS}s",
            }
        if "report" in job_result:
            self.usage.record_job(PlaceSearchJobReport(**job_result["report"]))

        if not job_result["ok"]:
            logger.warning(f"🔎 {search_kind} '{request.query}' failed: {job_result['error']}")
            if not is_prefetch and not answer.cancelled():
                answer.set_exception(
                    HTTPException(status_code=502, detail=f"Place search failed: {job_result['error']}")
                )
            return

        places: list[GoogleMapsPlaceResult] = []
        for place in job_result["result"]:
            places.append(GoogleMapsPlaceResult(**place))
        self.cache.store(request, places)
        if not is_prefetch and not answer.cancelled():
            answer.set_result(places)

    def build_usage_report(self) -> PlaceSearchUsageReport:
        prefetch_searches_waiting = len(self.queued_prefetch_keys)
        return PlaceSearchUsageReport(
            counting_since=self.usage.counting_since,
            live_searches_received=self.usage.live_searches_received,
            live_answered_from_cache=self.usage.live_answered_from_cache,
            prefetch_searches_received=self.usage.prefetch_searches_received,
            prefetch_skipped_already_kept_or_queued=self.usage.prefetch_skipped_already_kept_or_queued,
            sent_to_browsers=self.usage.sent_to_browsers,
            live_searches_waiting=self.waiting_searches.qsize() - prefetch_searches_waiting,
            prefetch_searches_waiting=prefetch_searches_waiting,
            total=self.usage.total,
            per_browser=self.usage.per_browser,
        )
