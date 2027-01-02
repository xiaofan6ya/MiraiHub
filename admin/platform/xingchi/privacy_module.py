"""Preserve the old module identity without coupling other platforms to Xingchi."""
import sys

from admin.platform import privacy_module as _shared

sys.modules[__name__] = _shared
