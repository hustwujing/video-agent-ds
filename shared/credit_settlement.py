"""Pure decision for one authorized, paid generation item. See standard 14.

The caller must fence the original identity, lock the item, read database time
after locking, and commit delivery, status and both monetary deltas atomically.
No decision here authorizes submission, retries, cancellation or capacity release.
"""
from dataclasses import dataclass
from enum import StrEnum, auto

from shared.credit_pricing import MAX_CREDIT_UNITS


class CreditState(StrEnum):
    FROZEN = auto()
    SETTLED = auto()
    RELEASED = auto()


class ProviderState(StrEnum):
    """Item-level evidence. A committed intent without a receipt is UNKNOWN."""

    NOT_SENT = auto()
    UNKNOWN = auto()
    ACCEPTED = auto()
    COMPLETED = auto()
    FAILED = auto()  # Definitive failure, including a final rejection.
    CANCELLED = auto()  # Verified terminal cancellation, never just an HTTP 200.
    CONFLICT = auto()


class DeliveryState(StrEnum):
    PENDING = auto()  # Includes recoverable download, validation or storage failures.
    UNDELIVERABLE = auto()  # Final, including a blocked dependency.
    PUBLISHING = auto()  # Verified and being published in this transaction.
    COMMITTED = auto()  # Recovery of an already durable, authorized delivery decision.


class Reason(StrEnum):
    ALREADY_CLOSED = auto()
    EXPIRED = auto()
    CONFLICT = auto()
    DELIVERED = auto()
    UNDELIVERABLE = auto()
    PROVIDER_CANCELLED = auto()
    PROVIDER_FAILED = auto()
    CANCELLED_BEFORE_SEND = auto()
    CANCEL_PENDING = auto()
    CANNOT_CANCEL = auto()
    UNCONFIRMED = auto()
    AWAITING_SUBMISSION = auto()
    AWAITING_PROVIDER = auto()
    AWAITING_DELIVERY = auto()


@dataclass(frozen=True, slots=True)
class Settlement:
    """Resulting state and incremental units. A replay returns zero deltas."""

    state: CreditState
    reason: Reason
    settle_units: int = 0
    release_units: int = 0


def _integer(value: int, field: str, minimum: int = 0, maximum: int = (1 << 63) - 1) -> None:
    # Keep integer arithmetic exact within signed BIGINT and reject bool.
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f'invalid {field}')


def decide_settlement(
    *,
    state: CreditState,
    frozen_units: int,
    deadline: int,
    now: int,
    provider: ProviderState,
    delivery: DeliveryState,
    cancel_requested: bool = False,
    cancel_supported: bool = False,
    charge_units: int | None = None,
    committed_at: int | None = None,
) -> Settlement:
    """Apply only to trusted facts for the same item, never a client payload.

    Amounts are in units of 0.0001 credit. frozen_units is the remaining hold.
    charge_units is the server price under the original terms, independent
    of the provider bill. Use one database time unit for now, the immutable
    deadline and committed_at. Only recovery may supply committed_at, never
    a provider or file timestamp.
    """
    if not isinstance(state, CreditState) or not isinstance(provider, ProviderState):
        raise ValueError('invalid credit or provider state')
    if not isinstance(delivery, DeliveryState):
        raise ValueError('invalid delivery state')
    if type(cancel_requested) is not bool or type(cancel_supported) is not bool:
        raise ValueError('invalid cancellation facts')
    _integer(now, 'now')
    _integer(deadline, 'deadline', 1)
    _integer(frozen_units, 'frozen_units', maximum=MAX_CREDIT_UNITS)
    if (state is CreditState.FROZEN) != (frozen_units > 0):
        raise ValueError('credit state and remaining hold disagree')

    delivering = delivery in (DeliveryState.PUBLISHING, DeliveryState.COMMITTED)
    if delivering != (charge_units is not None):
        raise ValueError('charge requires a verified delivery and vice versa')
    if charge_units is not None:
        _integer(charge_units, 'charge_units', maximum=MAX_CREDIT_UNITS)
    if (delivery is DeliveryState.COMMITTED) != (committed_at is not None):
        raise ValueError('only committed delivery requires its decision time')
    if committed_at is not None:
        _integer(committed_at, 'committed_at')
        if committed_at > now:
            raise ValueError('delivery decision is in the future')

    if state is not CreditState.FROZEN:
        return Settlement(state, Reason.ALREADY_CLOSED)

    # An earlier durable decision survives outages. New publication always
    # competes with expiry using the time read after taking the same lock.
    decision_time = now if committed_at is None else committed_at
    if decision_time >= deadline:
        return Settlement(CreditState.RELEASED, Reason.EXPIRED, release_units=frozen_units)
    if provider is ProviderState.CONFLICT or (delivering and provider is not ProviderState.COMPLETED):
        return Settlement(state, Reason.CONFLICT)

    if charge_units is not None:
        settle = min(charge_units, frozen_units)
        final = CreditState.SETTLED if settle else CreditState.RELEASED
        return Settlement(final, Reason.DELIVERED, settle, frozen_units - settle)

    if provider is ProviderState.CANCELLED:
        return Settlement(CreditState.RELEASED, Reason.PROVIDER_CANCELLED, release_units=frozen_units)
    if provider is ProviderState.FAILED:
        return Settlement(CreditState.RELEASED, Reason.PROVIDER_FAILED, release_units=frozen_units)
    if delivery is DeliveryState.UNDELIVERABLE:
        return Settlement(CreditState.RELEASED, Reason.UNDELIVERABLE, release_units=frozen_units)

    if provider is ProviderState.NOT_SENT:
        if cancel_requested:
            return Settlement(CreditState.RELEASED, Reason.CANCELLED_BEFORE_SEND, release_units=frozen_units)
        return Settlement(state, Reason.AWAITING_SUBMISSION)
    if provider is ProviderState.UNKNOWN:
        return Settlement(state, Reason.UNCONFIRMED)
    if provider is ProviderState.ACCEPTED:
        if cancel_requested:
            return Settlement(state, Reason.CANCEL_PENDING if cancel_supported else Reason.CANNOT_CANCEL)
        return Settlement(state, Reason.AWAITING_PROVIDER)
    if provider is ProviderState.COMPLETED:
        return Settlement(state, Reason.AWAITING_DELIVERY)
    raise ValueError('unhandled provider state')
