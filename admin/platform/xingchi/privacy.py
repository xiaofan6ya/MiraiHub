"""Legacy import for callers that explicitly request the Xingchi policy."""
import sys

from admin.platform.xingchi_privacy import policy as _policy

sys.modules[__name__] = _policy
