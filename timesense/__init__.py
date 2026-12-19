"""Time-Sense. Forecast, build, verify and replay a coding task."""

from pathlib import Path

# Keep a single import namespace across the source folders.
_package = Path(__file__).resolve().parent
__path__.extend(str(_package / folder) for folder in ("models", "benchmarks", "experiments", "reporting"))
