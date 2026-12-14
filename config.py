#!/usr/bin/python3
# -*- coding: utf-8 -*-

import logging
import multiprocessing as mp
import os

from dotenv import load_dotenv

load_dotenv()

SECRET_KEY = os.getenv("JWT_SECRET", "jwt_secret")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "60"))
RATE = os.getenv("RATE_LIMIT", "5/minute")
# Chromium browsers kept open. Server default: 2 per CPU core. Local runs set a small
# number (see .vscode/launch.json) so a dev PC is not filled with browsers.
WORKER_COUNT = int(os.getenv("WORKER_COUNT", str(mp.cpu_count() * 2)))
# Browsers kept open for Google Maps place searches (salesman location review). Each opens
# Google Maps once and then only switches the search, so Google sees one long visit
# instead of a new one per search. Each browser takes ~300 MB. A human reviews one store
# at a time and the next stores are searched ahead in a queue (prefetch), so 1 is enough;
# 2 is the most allowed.
PLACE_SEARCH_WORKER_COUNT = int(os.getenv("PLACE_SEARCH_WORKER_COUNT", "1"))
if not 1 <= PLACE_SEARCH_WORKER_COUNT <= 2:
    raise ValueError(f"PLACE_SEARCH_WORKER_COUNT must be 1 or 2, got {PLACE_SEARCH_WORKER_COUNT}")
# Searched places are kept this long, so stores searched ahead are still there when the
# salesman reaches them, and a repeated search does not reach Google.
PLACE_SEARCH_CACHE_HOURS = 12
# "Nothing found" is kept only this long: it can also mean Google was slow that time.
PLACE_SEARCH_EMPTY_RESULT_CACHE_MINUTES = 60
PLACE_SEARCH_CACHE_MAX_ENTRIES = 20000
# A kept search answers the same text searched again within this distance of where it
# was searched (about one city): the store's city ahead of time, the salesman's GPS later.
PLACE_SEARCH_CACHE_REUSE_DISTANCE_KILOMETRES = 50
# A place search that has not finished in this long counts as failed, so one stuck
# browser cannot hold up the queue.
PLACE_SEARCH_JOB_TIMEOUT_SECONDS = 60

# DataBase configuration
DB_FILE = os.getenv("SQLITE_DB_FILE", "traffic.db")
DB_URL = f"sqlite+aiosqlite:///{DB_FILE}"  # f"sqlite:///{DB_FILE}"

# Proxy Settings
PROXY_SERVER = os.getenv("PLAYWRIGHT_PROXY_SERVER")
PROXY_BYPASS = os.getenv("PLAYWRIGHT_PROXY_BYPASS")
PROXY_USERNAME = os.getenv("PLAYWRIGHT_PROXY_USERNAME")
PROXY_PASSWORD = os.getenv("PLAYWRIGHT_PROXY_PASSWORD")

# Configure logger
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("traffic_api")
