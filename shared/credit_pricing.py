"""Exact one-item pricing for an already selected, authorized media policy.

All results are integer units of 0.0001 credit. The CNY conversion is a base
equivalence only. Provider bills, discounts and payment flows are separate.
"""
from dataclasses import dataclass


CURRENCY = 'CNY'
CREDITS_PER_YUAN = 100
UNITS_PER_CREDIT = 10_000
MAX_CREDIT_UNITS = 10**18 - 1  # DECIMAL(18,4), scaled to integer units.
_WEIGHT_PER_UNIT = 100  # DECIMAL(18,6) has two more places than the ledger.


@dataclass(frozen=True, slots=True, kw_only=True)
class CreditPolicy:
    """Weights and minimum in whole credits or exact decimal credit strings."""

    unit_weight: int | str  # ai-tool media input_credit_weight per image or second.
    reference_weight: int | str
    minimum: int | str
    free: bool = False


def _scaled(value: int | str, scale: int, field: str) -> int:
    """Parse a nonnegative DECIMAL(18,scale) without casts through float."""
    if type(value) is int and 0 <= value < 10 ** (18 - scale):
        return value * 10**scale
    if type(value) is str and 0 < len(value) <= 19 and value.isascii():
        whole, point, fraction = value.partition('.')
        if (whole.isdigit() and len(whole) <= 18 - scale
                and (not point or (fraction.isdigit() and len(fraction) <= scale))):
            return int(whole + fraction.ljust(scale, '0'))
    raise ValueError(f'invalid {field}')


def credit_units(value: int | str) -> int:
    """Convert an exact nonnegative balance in credits to ledger units."""
    return _scaled(value, 4, 'credits')


def format_credits(units: int) -> str:
    """Format an account amount or signed ledger change without precision loss."""
    if type(units) is not int or not -MAX_CREDIT_UNITS <= units <= MAX_CREDIT_UNITS:
        raise ValueError('invalid credit units')
    whole, fraction = divmod(abs(units), UNITS_PER_CREDIT)
    return f'{"-" if units < 0 else ""}{whole}.{fraction:04d}'


def cny_to_credit_units(yuan: int | str) -> int:
    """One CNY equals 100 credits, making 0.000001 CNY one ledger unit."""
    return _scaled(yuan, 6, 'CNY amount')


def _quantity(value: int, field: str, minimum: int) -> int:
    if type(value) is not int or not minimum <= value < 1 << 63:
        raise ValueError(f'invalid {field}')
    return value


def _price(policy: CreditPolicy | None, quantity: int, reference_images: int | None) -> int:
    if not isinstance(policy, CreditPolicy):
        raise ValueError('missing or invalid credit policy')
    unit = _scaled(policy.unit_weight, 6, 'unit weight')
    reference = _scaled(policy.reference_weight, 6, 'reference weight')
    minimum = _scaled(policy.minimum, 6, 'minimum charge')
    if type(policy.free) is not bool or (policy.free and (unit or reference or minimum)):
        raise ValueError('invalid free policy')
    if policy.free:
        return 0
    if minimum % _WEIGHT_PER_UNIT:
        raise ValueError('minimum charge does not fit ledger precision')
    if reference_images is None:
        if reference:
            raise ValueError('video pricing cannot use an image reference weight')
        reference_images = 0

    # Sum the whole authorized item at six places. HALF_UP once at four
    # places, then apply the minimum once, as in ai-tool CreditService._calc.
    total = quantity * (unit + reference_images * reference)
    rounded = (total + _WEIGHT_PER_UNIT // 2) // _WEIGHT_PER_UNIT
    amount = max(rounded, minimum // _WEIGHT_PER_UNIT)
    if amount == 0:
        raise ValueError('paid item must have a positive price')
    if amount > MAX_CREDIT_UNITS:
        raise ValueError('price exceeds ledger precision')
    return amount


def price_image_units(policy: CreditPolicy | None, *, images: int, reference_images: int) -> int:
    """Price the output images in one item, counting references per output."""
    return _price(policy, _quantity(images, 'images', 1), _quantity(reference_images, 'reference images', 0))


def price_video_units(policy: CreditPolicy | None, *, billable_seconds: int) -> int:
    """Use the approved number of billable seconds without guessing duration rules."""
    return _price(policy, _quantity(billable_seconds, 'billable seconds', 1), None)
