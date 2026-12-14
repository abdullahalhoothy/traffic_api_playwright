"""Worker process for Google Maps place searches (POST /search-places).

Unlike the traffic workers, a place-search worker never restarts its browser on a
schedule: it opens one browser and one Google Maps page and runs every search inside
that page (see GoogleMapsSearchSession). A failed search only replaces the page.
If the browser itself dies the process exits and the pool's health check starts a new one.
"""

import asyncio
import multiprocessing as mp
import traceback
from multiprocessing import Queue

from playwright.async_api import async_playwright

from config import logger
from models import GoogleMapsPlaceSearchRequest
from playwright_place_search import GoogleMapsSearchSession
from worker_browser import launch_worker_browser


async def place_search_worker_loop(job_queue: Queue, result_queue: Queue) -> None:
    worker_name = mp.current_process().name
    playwright = await async_playwright().start()
    browser = await launch_worker_browser(playwright)
    search_session = GoogleMapsSearchSession(browser, worker_name)
    logger.info(f"✅ {worker_name} browser open")
    try:
        while browser.is_connected():
            job = await asyncio.get_running_loop().run_in_executor(None, job_queue.get)
            if job == "STOP":
                break
            job_id, job_payload = job
            search_request = GoogleMapsPlaceSearchRequest(**job_payload["search_request"])
            # A failed search is answered with its error and the worker carries on with a
            # fresh page, so one bad search does not cost the browser.
            try:
                places = await search_session.search(search_request)
                place_dicts = []
                for place in places:
                    place_dicts.append(place.model_dump())
                job_result = {
                    "ok": True,
                    "result": place_dicts,
                    "report": search_session.current_job_report.model_dump(),
                }
            except Exception as search_error:
                logger.error(
                    f"{worker_name}: search '{search_request.query}' failed: {search_error}\n"
                    f"{traceback.format_exc()}"
                )
                search_session.current_job_report.errors = 1
                job_result = {
                    "ok": False,
                    "error": str(search_error),
                    "report": search_session.current_job_report.model_dump(),
                }
            job_report = search_session.current_job_report
            logger.info(
                f"🔎 {worker_name} '{search_request.query}': "
                f"page_loads={job_report.page_loads} in_page={job_report.in_page_searches} "
                f"from_last={job_report.answered_from_last_search} "
                f"google_requests={job_report.google_requests} {job_report.seconds}s"
            )
            result_queue.put((job_id, job_result))
            if not job_result["ok"]:
                await search_session.discard_page()
    finally:
        await browser.close()
        await playwright.stop()
        logger.info(f"♻️ {worker_name} shutting down")


def place_search_worker_entrypoint(job_queue: Queue, result_queue: Queue) -> None:
    """Sync entrypoint required for multiprocessing."""
    asyncio.run(place_search_worker_loop(job_queue, result_queue))
