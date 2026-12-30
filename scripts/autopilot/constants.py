"""Shared constants for AutoPilot."""

from __future__ import annotations

import re

CLIP_RE = re.compile(
    r"^(?P<prefix>NO|EV|PA|LA)"
    r"(?P<date>\d{8})-(?P<time>\d{6})-"
    r"(?P<seq>\d+)(?P<cam>[FB])\.MP4$",
    re.IGNORECASE,
)

MODES = ("Normal", "Event", "Parking")
PREFIX_TO_MODE = {"NO": "Normal", "EV": "Event", "PA": "Parking", "LA": "Lapse"}

NORMAL_TRIP_GAP_SEC = 120.0
PAIR_START_MAX_DELTA_SEC = 2.0
CHAPTER_MIN_SEC = 10.0
MIN_CHAPTERS = 3
MAX_PUBLICATION_SEC = 12 * 3600
ENCODE_SEGMENT_TARGET_SEC = 600.0
DURATION_TOLERANCE_SEC = 1.0

ENCODER_DEFAULT = "h264_videotoolbox"
BITRATE_FAST = "8M"
BITRATE_QUALITY = "16M"
FPS_NORMAL_EVENT = 25
FPS_PARKING = 15

REGISTRY_INIT_MARKER = "INIT.json"
REGISTRY_PUBLICATIONS_DIR = "publications"
REGISTRY_MAP_FILE = "README.md"
REGISTRY_CATALOG_FILE = "youtube_catalog.json"
REGISTRY_GITHUB_URL = "https://github.com/cuthbertnogood/autopilot-clip-registry"