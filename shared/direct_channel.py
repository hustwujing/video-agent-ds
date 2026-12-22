"""One immutable catalog snapshot per process, loaded before admission."""
_current = None


def configure(catalog):
    from .direct_offers import load_offers
    global _current
    offers = load_offers(catalog)
    switched = catalog and (catalog.active_refs or any(
        route.price_version != 'unpriced' for route in catalog.routes.values()))
    _current = offers if switched else None
    return offers


def current():
    return _current
