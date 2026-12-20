"""Version information for ModelRouter."""

RELEASE = 0
FEATURE = 13
BUG = 1
BUILD = 33


def _check_non_negative_int(name, value):
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be a non-negative integer")
    if value < 0:
        raise ValueError(f"{name} must be a non-negative integer")


_check_non_negative_int("RELEASE", RELEASE)
_check_non_negative_int("FEATURE", FEATURE)
_check_non_negative_int("BUG", BUG)
_check_non_negative_int("BUILD", BUILD)

VERSION = f"{RELEASE}.{FEATURE}.{BUG}"
VERSION_ID = f"{VERSION}+build.{BUILD}"
VERSION_DOTTED = f"{RELEASE}.{FEATURE}.{BUG}.{BUILD}"      # release, feature, bug, build: the pages' footer
VERSION_TEXT = f"ModelRouter {VERSION} (build {BUILD})"
