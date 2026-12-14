"""App-wide settings (Setting table) with a 30-second in-process cache."""
import time

from newskill.extensions import db
from newskill.models import Setting

_settings_cache: dict = {}
_settings_cache_ts: float = 0.0
_SETTINGS_TTL = 30

def get_setting(key, default=""):
    global _settings_cache, _settings_cache_ts
    if time.time() - _settings_cache_ts > _SETTINGS_TTL:
        _settings_cache = {s.key: s.value for s in Setting.query.all()}
        _settings_cache_ts = time.time()
    return _settings_cache.get(key, default)

def set_setting(key, value):
    global _settings_cache_ts
    s = db.session.get(Setting, key)
    if s:
        s.value = value
    else:
        db.session.add(Setting(key=key, value=value))
    _settings_cache_ts = 0.0
