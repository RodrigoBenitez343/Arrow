"""Single source of truth for the Arrow build version.

Bumped per release.  The peer updater compares this against the signed channel
manifest; publish_release.py defaults to it when --version is omitted.
"""

APP_VERSION = "1.2.45"
