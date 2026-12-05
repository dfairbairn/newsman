"""Single source of truth for the newsman version (semantic versioning: MAJOR.MINOR.PATCH).

Bump this (and add a CHANGELOG.md entry) when cutting a release; pyproject.toml, every
CLI's --version flag, the web UI header and /api/stats all read it from here.
"""
__version__ = "0.2.0"
