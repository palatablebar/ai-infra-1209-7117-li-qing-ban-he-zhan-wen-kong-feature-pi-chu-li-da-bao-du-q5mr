"""Three-tier pyrometer and load-cell outage multiplexer with priority arbitration."""

from .contracts import (
    DEFAULT_SOURCE_PRIORITY,
    FallbackCandidate,
    OutageMuxError,
    OutageResolution,
    SensorChannelFallback,
)
from .service import PyrometerOutageMuxService

__all__ = [
    "DEFAULT_SOURCE_PRIORITY",
    "FallbackCandidate",
    "OutageMuxError",
    "OutageResolution",
    "PyrometerOutageMuxService",
    "SensorChannelFallback",
]
