"""One immutable catalog snapshot per process, loaded before admission."""
_current = None


def configure(catalog):
    from .direct_offers import load_offers
    global _current
    offers = load_offers(catalog)
    _current = offers
    return offers


def current():
    return _current
