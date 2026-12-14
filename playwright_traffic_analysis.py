#!/usr/bin/python3
# -*- coding: utf-8 -*-


import io
import math
import os
import re
import time
from collections import Counter
from contextlib import contextmanager
from typing import Any, Dict, Optional, Tuple, Union

import aiofiles
import numpy as np
from PIL import Image, ImageDraw
from playwright.async_api import BrowserContext, Page, ViewportSize

from config import logger

# Traffic color ranges in RGB - wider, more tolerant ranges
TRAFFIC_COLORS = {
    "dark_red": [(140, 0, 0), (200, 70, 70)],  # Wider range for dark red
    "red": [(220, 50, 40), (255, 110, 90)],  # Wider range for red
    "yellow": [(230, 170, 40), (255, 230, 100)],  # Wider range for yellow/orange
    "green": [(0, 180, 120), (60, 255, 190)],  # Wider range for green
    "gray": [(160, 170, 180), (200, 210, 220)],  # Slightly wider range for gray
}

TRAFFIC_SCORES = {"dark_red": 100, "red": 100, "yellow": 70, "green": 30, "gray": 0}


# Direction mappings for storefront orientation
DIRECTION_ANGLES = {
    "north": 0,
    "n": 0,
    "northeast": 45,
    "ne": 45,
    "east": 90,
    "e": 90,
    "southeast": 135,
    "se": 135,
    "south": 180,
    "s": 180,
    "southwest": 225,
    "sw": 225,
    "west": 270,
    "w": 270,
    "northwest": 315,
    "nw": 315,
}

DAY_MAP = {
    "sunday": 0,
    "monday": 1,
    "tuesday": 2,
    "wednesday": 3,
    "thursday": 4,
    "friday": 5,
    "saturday": 6,
}

DAY_MAP_BY_NUM = {v: k for k, v in DAY_MAP.items()}

TRAFFIC_SCREENSHOTS_STATIC_PATH = os.path.join(
    os.path.dirname(__file__),
    "static",
    "images",
    "traffic_screenshots",
)
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36"


@contextmanager
def timer(operation_name: str):
    start = time.time()
    yield
    duration = time.time() - start
    logger.info(f"⏱️  {operation_name}: {duration:.2f}s")


# Google shows its cookie banner only to some regions (e.g. the EU server); elsewhere each
# missing button would otherwise wait the default 30 s.
COOKIE_BUTTON_CLICK_SECONDS = 3


def sec(timeout: int | float) -> int | float:
    return timeout * 1000


def google_map_url(lat: float, lng: float, *, zoom: int = 18) -> str:
    return f"https://www.google.com/maps/@{lat},{lng},{zoom}z/data=!5m1!1e1?hl=en&gl=us"


# ------------------------ image processing section ----------------------#
def classify_traffic_color(rgb: Tuple[int, int, int]) -> str:
    """Classify RGB color into traffic categories"""
    for traffic_type, (min_rgb, max_rgb) in TRAFFIC_COLORS.items():
        # Check if color is within range
        if all(
            min_val <= rgb[i] <= max_val
            for i, (min_val, max_val) in enumerate(zip(min_rgb, max_rgb))
        ):
            return traffic_type
    return "gray"  # Default to gray if no range matches


def add_pin_to_image(image: Image.Image, storefront_direction: str = "north") -> None:
    """Add a pin marker and directional cone to the center of the image for verification"""
    try:
        # Get image center
        width, height = image.size
        center_x, center_y = width // 2, height // 2

        # Add directional cone for storefront direction
        _add_directional_arrow(image, center_x, center_y, storefront_direction)

    except Exception as e:
        logger.error(f"Failed to add pin to image: {e}")


def _add_directional_arrow(
    image: Image.Image, center_x: int, center_y: int, direction: str
) -> None:
    """Draw a pin with a directional cone pointing towards the storefront direction"""

    draw = ImageDraw.Draw(image)

    # Pin head (smaller circle)
    pin_head_size = 8
    draw.ellipse(
        [
            center_x - pin_head_size,
            center_y - pin_head_size,
            center_x + pin_head_size,
            center_y + pin_head_size,
        ],
        fill="purple",
        outline="black",
        width=1,
    )

    # Directional cone
    direction_angle = DIRECTION_ANGLES.get(direction.lower(), 0)
    # angle_rad = math.radians(direction_angle)

    # Cone parameters
    cone_length = 52  # 75% larger cone
    cone_width_degrees = 25  # Half-width of the cone's base in degrees

    # Calculate the three points of the cone
    # Point 1: Tip of the cone (at the center of the circle)
    p1 = (center_x, center_y)

    # Point 2: Base of the cone
    angle2 = math.radians(direction_angle - cone_width_degrees)
    p2 = (
        center_x + cone_length * math.sin(angle2),
        center_y - cone_length * math.cos(angle2),
    )

    # Point 3: Base of the cone
    angle3 = math.radians(direction_angle + cone_width_degrees)
    p3 = (
        center_x + cone_length * math.sin(angle3),
        center_y - cone_length * math.cos(angle3),
    )

    draw.polygon([p1, p2, p3], fill="hotpink", outline="black")

    logger.info(f"Directional cone added pointing {direction}")


def _analyze_annular_zone(
    image_array: np.ndarray,
    center_x: int,
    center_y: int,
    height: int,
    width: int,
    inner_radius: int,
    outer_radius: int,
    zone_name: str,
    traffic_analysis: Dict[str, Any],
    excluded_pixels: Optional[set[Tuple[int, int]]] = None,
):
    """
    Analyzes an annular (ring-shaped) zone for traffic colors, excluding specified pixels.
    """
    if excluded_pixels is None:
        excluded_pixels = set()

    zone_colors = []
    pixels_in_zone = 0

    for y in range(
        max(0, center_y - outer_radius), min(height, center_y + outer_radius + 1)
    ):
        for x in range(
            max(0, center_x - outer_radius), min(width, center_x + outer_radius + 1)
        ):
            distance = math.sqrt((x - center_x) ** 2 + (y - center_y) ** 2)
            if (
                inner_radius < distance <= outer_radius
                and (x, y) not in excluded_pixels
            ):
                rgb = tuple(image_array[y, x][:3])
                color_type = classify_traffic_color(rgb)
                zone_colors.append(color_type)
                pixels_in_zone += 1

    # Calculate zone score, ignoring gray pixels
    non_gray_colors = [c for c in zone_colors if c != "gray"]
    if non_gray_colors:
        color_counts = Counter(non_gray_colors)
        zone_score = sum(
            count * TRAFFIC_SCORES[color] for color, count in color_counts.items()
        ) / len(non_gray_colors)
    else:
        zone_score = 0  # If only gray pixels, score is 0

    traffic_analysis["area_scores"][zone_name] = {
        "score": zone_score,
        "pixels": pixels_in_zone,
        "colors": dict(Counter(zone_colors)),  # Report all colors, even gray
    }

    # Update overall color distribution
    for color, count in Counter(zone_colors).items():
        traffic_analysis["color_distribution"][color] += count

    logger.info(
        f"Analyzed {zone_name} zone: Score={zone_score}, Pixels={pixels_in_zone}"
    )


def find_storefront_traffic(
    image_array: np.ndarray,
    center_x: int,
    center_y: int,
    storefront_direction: str,
    max_distance: int = 50,
) -> Tuple[Dict[str, Any], set[Tuple[int, int]]]:
    """
    Find the closest traffic color to the center point using a cone search.

    Args:
        image_array: The image as a numpy array.
        center_x, center_y: Center coordinates of the image.
        storefront_direction: Direction the storefront faces (e.g., 'north', 'northeast').
        max_distance: Maximum distance to search in pixels (default 50m).

    Returns:
        A tuple containing:
        - A dictionary with the storefront analysis results.
        - A set of (x, y) coordinates of pixels checked within the cone.
    """
    height, width = image_array.shape[:2]
    checked_cone_pixels = set()

    # Define angle ranges for cone search based on storefront direction
    # Cone width is 60 degrees (30 degrees on each side of the center direction)
    direction_angle = DIRECTION_ANGLES.get(storefront_direction.lower(), 0)
    min_angle = (direction_angle - 30 + 360) % 360
    max_angle = (direction_angle + 30) % 360

    # Adjust for wrapping around 0/360 degrees
    angle_range = []
    if min_angle < max_angle:
        angle_range = range(min_angle, max_angle + 1, 5)
    else:  # Case where cone crosses the 0/360 boundary (e.g., north: 330-30)
        angle_range = list(range(min_angle, 360, 5)) + list(range(0, max_angle + 1, 5))

    # Search in an expanding cone for the first non-gray pixel
    for distance in range(1, max_distance + 1):  # Include max_distance
        for angle in angle_range:
            angle_rad = math.radians(angle)
            x = int(
                center_x + distance * math.sin(angle_rad)
            )  # Swapped sin/cos for correct orientation
            y = int(
                center_y - distance * math.cos(angle_rad)
            )  # Y is inverted in image coordinates

            if 0 <= x < width and 0 <= y < height:
                checked_cone_pixels.add((x, y))  # Add pixel to set of checked pixels
                rgb = tuple(image_array[y, x][:3])
                color_type = classify_traffic_color(rgb)

                if color_type != "gray":
                    logger.info(
                        f"Storefront traffic found: {color_type} at distance {distance}px in {storefront_direction} cone"
                    )
                    return {
                        "found": True,
                        "color": color_type,
                        "distance": distance,
                        "score": TRAFFIC_SCORES[color_type],
                    }, checked_cone_pixels

    # If no traffic is found, return default gray score and all checked pixels
    return {
        "found": False,
        "color": "gray",
        "distance": max_distance,
        "score": 0,
    }, checked_cone_pixels


def analyze_traffic_in_image(
    image: Image.Image,
    center_lat: float,
    center_lng: float,
    storefront_direction: str = "north",
) -> Dict[str, Any]:
    """Analyze traffic colors in the screenshot image with circular storefront detection"""
    try:
        # Load the image
        image_array = np.array(image)  # np.array(Image.open(image_path))

        height, width = image_array.shape[:2]
        center_x, center_y = width // 2, height // 2

        # Define analysis zones (in pixels from center)
        # Zoom level 18 corresponds to approximately 20m scale
        pixels_per_meter = 1.5  # Adjusted for zoom level 18 (20m scale)

        # Define radii for distinct annular zones
        storefront_cone_radius_px = int(50 * pixels_per_meter)
        full_50m_circle_radius_px = int(
            50 * pixels_per_meter
        )  # Full 50m circle for the first area score
        outer_100m_zone_radius_px = int(
            100 * pixels_per_meter
        )  # Outer radius for 50m-100m ring
        outer_150m_zone_radius_px = int(
            150 * pixels_per_meter
        )  # Outer radius for 100m-150m ring

        traffic_analysis = {
            "storefront_score": 0,
            "area_scores": {},
            "total_pixels_analyzed": 0,
            "color_distribution": {color: 0 for color in TRAFFIC_COLORS.keys()},
            "storefront_details": {},
        }

        # Find storefront traffic using cone search
        storefront_result, cone_pixels_checked = find_storefront_traffic(
            image_array,
            center_x,
            center_y,
            storefront_direction,
            storefront_cone_radius_px,
        )

        traffic_analysis["storefront_details"] = storefront_result
        traffic_analysis["storefront_score"] = storefront_result["score"]

        # Update color distribution with storefront findings
        if storefront_result["found"]:
            traffic_analysis["color_distribution"][storefront_result["color"]] += 1

        # Analyze the 50m area (full circle excluding the cone)
        zone_colors_50m_full_circle = []
        pixels_in_zone_50m_full_circle = 0
        for y in range(
            max(0, center_y - full_50m_circle_radius_px),
            min(height, center_y + full_50m_circle_radius_px + 1),
        ):
            for x in range(
                max(0, center_x - full_50m_circle_radius_px),
                min(width, center_x + full_50m_circle_radius_px + 1),
            ):
                distance = math.sqrt((x - center_x) ** 2 + (y - center_y) ** 2)
                if (
                    distance <= full_50m_circle_radius_px
                    and (x, y) not in cone_pixels_checked
                ):
                    rgb = tuple(image_array[y, x][:3])
                    color_type = classify_traffic_color(rgb)
                    zone_colors_50m_full_circle.append(color_type)
                    pixels_in_zone_50m_full_circle += 1

        non_gray_colors_50m_full_circle = [
            c for c in zone_colors_50m_full_circle if c != "gray"
        ]
        if non_gray_colors_50m_full_circle:
            color_counts_50m_full_circle = Counter(non_gray_colors_50m_full_circle)
            zone_score_50m_full_circle = sum(
                count * TRAFFIC_SCORES[color]
                for color, count in color_counts_50m_full_circle.items()
            ) / len(non_gray_colors_50m_full_circle)
        else:
            zone_score_50m_full_circle = 0

        traffic_analysis["area_scores"]["50m"] = {
            "score": zone_score_50m_full_circle,
            "pixels": pixels_in_zone_50m_full_circle,
            "colors": dict(Counter(zone_colors_50m_full_circle)),
        }
        for color, count in Counter(zone_colors_50m_full_circle).items():
            traffic_analysis["color_distribution"][color] += count
        logger.info(
            f"Analyzed 50m full circle (excluding cone) zone: Score={zone_score_50m_full_circle}, Pixels={pixels_in_zone_50m_full_circle}"
        )

        # Analyze the 100m area (annular region from 50m to 100m)
        _analyze_annular_zone(
            image_array,
            center_x,
            center_y,
            height,
            width,
            full_50m_circle_radius_px,
            outer_100m_zone_radius_px,
            "100m",
            traffic_analysis,
        )

        # Analyze the 150m area (annular region from 100m to 150m)
        _analyze_annular_zone(
            image_array,
            center_x,
            center_y,
            height,
            width,
            outer_100m_zone_radius_px,
            outer_150m_zone_radius_px,
            "150m",
            traffic_analysis,
        )

        traffic_analysis["total_pixels_analyzed"] = sum(
            traffic_analysis["color_distribution"].values()
        )

        return traffic_analysis

    except Exception as e:
        logger.error(f"Failed to analyze traffic in image: {e}")
        return {}


def calculate_final_traffic_score(analysis: Dict[str, Any]) -> Dict[str, Any]:
    """Calculate final traffic score based on analysis"""
    if not analysis:
        return {"score": 0, "details": "Analysis failed"}

    # 60% weight for storefront traffic
    storefront_score = analysis.get("storefront_score", 0)
    storefront_weight = 0.1  # lowered until storefront direction can be extracted
    logger.info(f"Storefront Score: {storefront_score}, Weight: {storefront_weight}")

    # 40% weight for surrounding area traffic with distance multipliers
    area_weight = 0.9
    area_score = 0
    total_weighted_pixels = 0

    area_scores = analysis.get("area_scores", {})
    multipliers = {"50m": 1.0, "100m": 0.5, "150m": 0.25}

    logger.info("Calculating area scores:")
    for zone, multiplier in multipliers.items():
        if zone in area_scores:
            zone_data = area_scores[zone]
            zone_score = zone_data.get("score", 0)
            zone_pixels = zone_data.get("pixels", 0)

            logger.info(
                f"  Zone '{zone}': Score={zone_score}, Pixels={zone_pixels}, Multiplier={multiplier}"
            )

            weighted_contribution = zone_score * multiplier * zone_pixels
            area_score += weighted_contribution
            total_weighted_pixels += zone_pixels * multiplier
            logger.info(
                f"    Weighted contribution for '{zone}': {weighted_contribution}"
            )

    if total_weighted_pixels > 0:
        area_score = area_score / total_weighted_pixels
        logger.info(f"Total weighted pixels for area: {total_weighted_pixels}")
        logger.info(f"Final calculated area score: {area_score}")
    else:
        area_score = 0  # If only gray pixels, score is 0
        logger.info("No non-gray pixels in surrounding area, area score is 0.")

    # Calculate final score
    final_score = (storefront_score * storefront_weight) + (area_score * area_weight)
    logger.info(
        f"Final Score Calculation: ({storefront_score} * {storefront_weight}) + ({area_score} * {area_weight}) = {final_score}"
    )

    return {
        "score": round(final_score, 2),
        "storefront_score": storefront_score,
        "area_score": round(area_score, 2),
        "storefront_weight": storefront_weight,
        "area_weight": area_weight,
        "total_pixels_analyzed": analysis.get("total_pixels_analyzed", 0),
        "color_distribution": analysis.get("color_distribution", {}),
        "area_details": area_scores,
    }


# ------------------------ end image processing section ----------------------#


async def get_traffic_screenshot(
    page: Page,
) -> bytes:
    try:
        screenshot_bytes = await page.screenshot(type="png")
        logger.info("Screenshot captured at 20m zoom level.")
        return screenshot_bytes
    except Exception as screenshot_error:
        raise Exception(f"Failed to capture screenshot: {screenshot_error}")


async def select_typical_mode(page: Page) -> bool:
    try:
        # await page.wait_for_selector(".app-center-widget-holder", timeout=sec(100))

        await page.get_by_role("button", name="Live traffic").click()
        # await page.wait_for_timeout(sec(1))
        await page.get_by_role("menuitemradio", name="Typical traffic").click()
        # await page.wait_for_timeout(sec(1))
        logger.info("Typical traffic mode selected")
        # await page.wait_for_timeout(sec(2))
        return True
    except Exception as err:
        logger.warning(f"Failed to select the traffic typical mode: {err}")

    return False


async def select_typical_mode_day(page: Page, day_of_week: str | int) -> None:
    try:
        if isinstance(day_of_week, int):
            day_index = day_of_week
        else:
            day_index = DAY_MAP.get(day_of_week.strip().lower(), 0)

        day_selector = 'div[role="dialog"][aria-label="Traffic"] button[role="radio"][data-day_index]'
        await page.wait_for_selector(day_selector)

        day_index = DAY_MAP.get(str(day_of_week).strip().lower(), 0)
        await page.evaluate(
            f"document.querySelectorAll('{day_selector}')[{day_index}]?.click();"
        )
        await page.wait_for_timeout(sec(1))
        logger.info(
            f"Successfully selected {DAY_MAP_BY_NUM[day_index].capitalize()} for Typical mode"
        )
    except Exception as err:
        logger.warning(f"Failed to select the traffic day of week: {err}")


def calculate_slider_percentage(time_str: str) -> float:
    # Match strings like "6am", "10:30 PM", "9 AM"
    match = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*([AP]M)$", time_str.strip().upper())

    # Default to 9:00 AM (18.75% of the slider) if parsing fails
    if not match:
        return 18.75

    hour = int(match.group(1))
    minute = int(match.group(2) or 0)
    meridiem = match.group(3)

    if meridiem == "PM" and hour != 12:
        hour += 12
    elif meridiem == "AM" and hour == 12:
        hour = 0

    total_minutes = (hour * 60) + minute

    # Set boundaries in minutes (6 AM = 360, 10 PM = 1320)
    min_minutes = 360
    max_minutes = 1320

    # Clamp input to map boundaries
    total_minutes = max(min_minutes, min(total_minutes, max_minutes))

    # Calculate percentage across the 960-minute span
    return ((total_minutes - min_minutes) / 960) * 100


async def select_typical_mode_time(page: Page, target_time: str) -> None:
    try:
        # Get dynamic percentage (0 to 100)
        pos = calculate_slider_percentage(target_time)

        slider_track = page.locator('div[jsaction="layer.timeClicked"]').first
        await slider_track.wait_for(state="visible", timeout=5000)

        track_box = await slider_track.bounding_box()
        if track_box:
            # Apply percentage to the slider's physical width
            target_x = track_box["x"] + ((pos / 100) * track_box["width"])
            target_y = track_box["y"] + (track_box["height"] / 2)

            await page.mouse.click(target_x, target_y)

        await page.wait_for_timeout(1000)
        logger.info(f"Successfully set slider to {target_time} ({pos:.1f}%)")

    except Exception as err:
        logger.warning(f"Failed to adjust the traffic time: {err}")


async def cleaning_up_unimportant_elements(page: Page) -> None:
    try:
        await page.evaluate("""
            // Remove only the most obstructive elements
            const selectors = [
                '#assistive-chips',
                '#omnibox-container',
                '#vasquette',
                '.app-viewcard-strip',
                '.scene-footer-container',
                '.XltNde'
            ];
            selectors.forEach(sel => {
                const el = document.querySelector(sel);
                if (el) el.remove();
            });
            """)
        logger.info("Successfully cleaned up UI elements")
    except Exception as cleanup_error:
        logger.warning(f"Failed to clean up UI elements: {cleanup_error}")


async def capture_google_maps_screenshot(
    context: BrowserContext,
    lat: float,
    lng: float,
    day_of_week: Optional[Union[str, int]] = None,
    target_time: Optional[str] = None,
    zoom: Optional[int] = 18,
) -> tuple[bytes | None, bool]:

    page = None
    live_traffic = True
    screenshot_bytes = None

    try:
        with timer(f"Create new page for {lat},{lng}"):
            page = await context.new_page()

        with timer(f"Loading map url for {lat},{lng}"):
            map_url = google_map_url(
                lat, lng, zoom=zoom if isinstance(zoom, int) else 18
            )
            await page.goto(map_url, wait_until="domcontentloaded", timeout=sec(10))

            logger.info(f"Loading Google Maps URL: {map_url}")
            # await page.wait_for_timeout(sec(10))

        # Zoom operations to trigger data refresh
        # Position the mouse in the center of the map first
        with timer(f"Zoom Operation for {lat},{lng}"):
            await page.mouse.move(
                page.viewport_size.get("width", 600) // 2,
                page.viewport_size.get("height", 400) // 2,
            )
            await page.mouse.wheel(0, 100)
            await page.wait_for_timeout(500)
            # for i in range(3):
            #     await page.mouse.wheel(0, 100 * (-1 if i == 0 else 1))
            #     await page.wait_for_timeout(500)

        # Select traffic type (typical or live)
        if day_of_week or target_time:
            with timer(f"Select Typical mode for {lat},{lng}"):
                if await select_typical_mode(page):
                    if day_of_week is not None:
                        await select_typical_mode_day(page, day_of_week)
                    if target_time is not None:
                        await select_typical_mode_time(page, target_time)

                    live_traffic = False

        # await cleaning_up_unimportant_elements(page)

        with timer(f"Take Screenshot for {lat},{lng}"):
            screenshot_bytes = await get_traffic_screenshot(page)

    except Exception as err:
        logger.error(f"Failed to capture Google Maps screenshot at {lat}, {lng}: {err}")
    finally:
        if page:
            await page.close()

    return screenshot_bytes, live_traffic


def process_screenshot(
    screenshot_bytes: bytes, lat: float, lng: float, storefront_direction: str = "north"
) -> tuple[bytes, dict[str, Any]]:
    with Image.open(io.BytesIO(screenshot_bytes)) as image:
        # Add pin to image
        add_pin_to_image(image, storefront_direction)

        # Analyze traffic
        analysis = analyze_traffic_in_image(image, lat, lng, storefront_direction)

        # Convert back to bytes
        with io.BytesIO() as output_buffer:
            image.save(output_buffer, format="PNG")
            pinned_image_bytes = output_buffer.getvalue()

        return pinned_image_bytes, analysis


async def save_screenshot(
    image_bytes: bytes,
    lat: float,
    lng: float,
    day_of_week: Optional[str] = None,
    target_time: Optional[str] = None,
) -> tuple[str, str]:
    safe_day_of_week = (
        str(day_of_week).replace(" ", "_") if day_of_week is not None else "no_day"
    )
    safe_target_time = (
        str(target_time).replace(":", "-") if target_time is not None else "no_time"
    )

    filename = f"traffic_{lat}_{lng}_{safe_day_of_week}_{safe_target_time}_pinned.png"
    static_path = os.path.join(
        TRAFFIC_SCREENSHOTS_STATIC_PATH,
        filename,
    )

    async with aiofiles.open(static_path, "wb") as f:
        await f.write(image_bytes)

    return static_path, filename


async def analyze_location_traffic(
    context: BrowserContext,
    lat: float,
    lng: float,
    day_of_week: Optional[str] = None,
    target_time: Optional[str] = None,
    storefront_direction: str = "north",
    zoom: Optional[int] = 18,
    *,
    save_to_static: bool = False,
    request_base_url: Optional[str] = None,
) -> dict[str, Any]:

    if not context:
        error_msg = f"Failed to setup Browser for location ({lat}, {lng})."
        logger.error(error_msg)
        raise Exception(error_msg)

    try:
        # Capture screenshot
        with timer(f"Browser automation for {lat},{lng}"):
            screenshot_bytes, live_traffic = await capture_google_maps_screenshot(
                context,
                lat,
                lng,
                day_of_week=day_of_week,
                target_time=target_time,
                zoom=zoom,
            )

        if not screenshot_bytes:
            error_msg = f"Failed to capture screenshot for location ({lat}, {lng})."
            logger.error(error_msg)
            raise Exception(error_msg)

        # Image processor
        with timer(f"Image processing for {lat},{lng}"):
            pinned_image_bytes, analysis = process_screenshot(
                screenshot_bytes, lat, lng, storefront_direction
            )

        if not analysis:
            error_msg = f"Failed to analyze traffic in screenshot for location ({lat}, {lng}). Image analysis returned no results."
            logger.error(error_msg)
            raise Exception(error_msg)

        # Calculate final score
        with timer(f"Score calculation for {lat},{lng}"):
            result = calculate_final_traffic_score(analysis)

        # Handle static file saving if requested
        if save_to_static:
            with timer(f"Screenshot saving for {lat},{lng}"):
                static_path, filename = await save_screenshot(
                    pinned_image_bytes, lat, lng, day_of_week, target_time
                )

            result["screenshot_path"] = static_path
            result["screenshot_name"] = filename

            # Generate screenshot URL if base_url is provided
            if request_base_url:
                try:
                    static_root = os.path.dirname(
                        os.path.dirname(TRAFFIC_SCREENSHOTS_STATIC_PATH)
                    )
                    rel_path = os.path.relpath(static_path, static_root)
                    screenshot_url = (
                        f"{request_base_url}/static/{rel_path.replace(os.sep, '/')}"
                    )
                    result["screenshot_url"] = screenshot_url
                    logger.info(f"Generated screenshot URL: {screenshot_url}")
                except Exception as e:
                    logger.warning(f"Failed to generate screenshot URL: {e}")

        # Add metadata
        result.update(
            {
                "method": "google_maps_screenshot_async",
                "coordinates": {"lat": lat, "lng": lng},
                "analysis_timestamp": time.time(),
                "storefront_details": analysis.get("storefront_details", {}),
                "traffic_type": "live" if live_traffic else "typical",
            }
        )

        logger.info(
            f"Google Maps traffic analysis completed for {lat}, {lng}: Score {result['score']}"
        )

        return result

    except Exception as err:
        error_msg = f"Google Maps traffic analysis failed for location ({lat}, {lng}): {str(err)}"
        logger.error(error_msg)
        raise Exception(error_msg) from err


async def accept_cookies(page: Page) -> bool:
    """Accept cookies if present"""
    # Try multiple possible cookie button selectors
    selectors = (
        "Accept all",
        "I agree",
        "Accept",
    )

    for selector in selectors:
        try:
            await page.get_by_role("button", name=selector).click(timeout=sec(COOKIE_BUTTON_CLICK_SECONDS))
            await page.wait_for_timeout(sec(2))
            return True
        except Exception:
            continue
    raise


async def setup_context_with_cookies(browser: BrowserContext) -> BrowserContext:
    """Setup context and accept cookies once for all pages"""

    with timer(f"Create new context and accept cookies"):
        context = await browser.new_context(
            locale="en-US",
            viewport=ViewportSize(width=1200, height=800),
            user_agent=USER_AGENT,
        )

        setup_page = None
        try:
            # Create a temporary page to accept cookies once for this context
            setup_page = await context.new_page()
            await setup_page.goto(
                google_map_url(0, 0, zoom=0),
                wait_until="domcontentloaded",
                timeout=sec(10),
            )
            await accept_cookies(setup_page)
            logger.info("Cookie banner accepted")
        except Exception:
            logger.info("No cookie banner found")
        finally:
            if setup_page:
                await setup_page.close()

        return context
