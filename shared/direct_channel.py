"""One immutable catalog snapshot per process, loaded before admission."""
_current = None


def configure(catalog):
    from .direct_offers import load_offers
    from .runtime_config import validate_direct_slots
    global _current
    if catalog is not None:
        validate_direct_slots(roles=(r.adapter.role for r in catalog.routes.values()))
    offers = load_offers(catalog)
    _current = offers
    return offers


def current():
    return _current
