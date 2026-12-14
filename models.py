#!/usr/bin/python3
# -*- coding: utf-8 -*-

from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, PositiveInt


class Token(BaseModel):
    access_token: str
    token_type: str


class LocationData(BaseModel):
    lat: float = Field(..., ge=-90, le=90, description="Latitude between -90 and 90")
    lng: float = Field(
        ..., ge=-180, le=180, description="Longitude between -180 and 180"
    )
    storefront_direction: str = Field(
        default="north", description="Direction the storefront faces"
    )
    day: Optional[str] = Field(
        default=None, description="Day of week (e.g., Monday, Tuesday)"
    )
    time: Optional[str] = Field(
        default=None, description="Time in format like 10PM, 8:30AM"
    )
    zoom: Optional[int] = Field(default=18, description="Map URL Zoom value")


class LocationRequest(BaseModel):
    save_to_static: bool = Field(
        default=False, description="Save screenshot to static path"
    )
    save_to_db: bool = Field(default=False, description="Save results to database")
    location: LocationData = Field(..., description="Location data for analysis")


class LocationResponse(BaseModel):
    request_id: str
    result: Dict[str, Any]
    saved_to_db: bool = Field(
        default=False, description="Whether result was saved to database"
    )
    saved_to_static: bool = Field(
        default=False, description="Whether screenshot was saved to static files"
    )


class MultiLocationRequest(BaseModel):
    save_to_static: bool = Field(
        default=False, description="Save screenshots to static path"
    )
    save_to_db: bool = Field(default=False, description="Save results to database")
    locations: List[LocationData] = Field(
        ...,
        min_length=1,
        max_length=20,
        description="List of locations to analyze",
    )


class MultiLocationResponse(BaseModel):
    request_id: str
    locations_count: int
    completed: int
    result: List[Dict[str, Any]]
    saved_to_db: bool = Field(
        default=False, description="Whether results were saved to database"
    )
    saved_to_static: bool = Field(
        default=False, description="Whether screenshots were saved to static files"
    )
    error: Optional[str] = None


class GoogleMapsPlaceSearchRequest(BaseModel):
    """Body for ``POST /search-places``: a Google Maps search near a point."""

    query: str = Field(..., min_length=1, description="What to type into Google Maps search")
    lat: float = Field(..., ge=-90, le=90, description="Latitude the search is centred on")
    lng: float = Field(..., ge=-180, le=180, description="Longitude the search is centred on")
    zoom: int = Field(default=14, ge=3, le=21, description="Map zoom the search runs at")
    language: Literal["ar", "en"] = Field(default="en", description="Google Maps UI language")
    max_results: PositiveInt = Field(default=10, le=20, description="Most places to return")


class GoogleMapsPlaceResult(BaseModel):
    """One place from the Google Maps results list."""

    name: str
    address: str
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)
    google_maps_url: str


class PlaceSearchUsage(BaseModel):
    """How often place searches reached Google. Kept per browser and in total."""

    searches: int = 0
    page_loads: int = Field(default=0, description="Google Maps opened by URL (first search, or a reload)")
    in_page_searches: int = Field(default=0, description="Search run inside an already open Google Maps page (no page load)")
    answered_from_last_search: int = Field(default=0, description="Same text as this browser's last search; Google not asked")
    google_requests: int = Field(default=0, description="HTTP requests the browser sent to Google hosts")
    captchas: int = 0
    errors: int = 0


class PlaceSearchJobReport(PlaceSearchUsage):
    """What one place search cost; every field of PlaceSearchUsage counts this search only."""

    worker_name: str
    seconds: float = 0.0


class PlaceSearchPrefetchRequest(BaseModel):
    """Body for ``POST /search-places/prefetch``: searches to run ahead, in this order,
    whenever no salesman is waiting for a search."""

    searches: List[GoogleMapsPlaceSearchRequest] = Field(..., min_length=1, max_length=5000)


class PlaceSearchPrefetchResponse(BaseModel):
    queued: int
    skipped_already_kept_or_queued: int


class PlaceSearchUsageReport(BaseModel):
    """Body of ``GET /search-places/stats``: counts since the service started."""

    counting_since: datetime
    live_searches_received: int = Field(description="Searches a salesman is waiting for")
    live_answered_from_cache: int
    prefetch_searches_received: int = Field(description="Searches asked for ahead of time")
    prefetch_skipped_already_kept_or_queued: int
    sent_to_browsers: int
    live_searches_waiting: int
    prefetch_searches_waiting: int
    total: PlaceSearchUsage
    per_browser: Dict[str, PlaceSearchUsage]
