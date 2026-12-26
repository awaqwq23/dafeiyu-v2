"""Read-only media sensors and owner-directed research."""

from .manager import SensorManager
from .web_reader import WebReader

__all__ = ["SensorManager", "WebReader"]
