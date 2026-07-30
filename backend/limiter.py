"""
backend/limiter.py
───────────────────
Standalone slowapi Limiter instance.

Imported by both main.py (to register the exception handler)
and all routers (to apply the @limiter.limit decorator).

Keeping it here breaks the circular import that occurs when
routers try to import limiter from backend.main.
"""

from slowapi import Limiter
from slowapi.util import get_remote_address

limiter = Limiter(key_func=get_remote_address)
