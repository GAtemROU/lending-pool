# pragma version ~=0.4.3
"""
@title Jump Rate Interest Model
@license MIT
@notice Utilization-based borrow rate with a "kink". Below the kink the
        rate grows slowly; above it the rate grows steeply to push
        utilization back down and protect lender liquidity.

            rate(U) = base + U * multiplier                          (U <= kink)
            rate(U) = base + kink * multiplier + (U - kink) * jump   (U >  kink)

        All parameters are annual rates scaled by 1e18 (WAD). The model
        returns a per-second rate, also scaled by 1e18.
"""

WAD: constant(uint256) = 10**18
SECONDS_PER_YEAR: constant(uint256) = 365 * 86400

base_rate_per_second: public(immutable(uint256))
multiplier_per_second: public(immutable(uint256))
jump_multiplier_per_second: public(immutable(uint256))
kink: public(immutable(uint256))


@deploy
def __init__(
    base_rate_per_year: uint256,
    multiplier_per_year: uint256,
    jump_multiplier_per_year: uint256,
    _kink: uint256,
):
    """
    @param base_rate_per_year Borrow rate at 0% utilization (WAD, e.g. 2e16 = 2%)
    @param multiplier_per_year Slope below the kink (WAD)
    @param jump_multiplier_per_year Slope above the kink (WAD)
    @param _kink Utilization at which the jump slope kicks in (WAD, <= 1e18)
    """
    assert _kink <= WAD, "kink > 100%"
    base_rate_per_second = base_rate_per_year // SECONDS_PER_YEAR
    multiplier_per_second = multiplier_per_year // SECONDS_PER_YEAR
    jump_multiplier_per_second = jump_multiplier_per_year // SECONDS_PER_YEAR
    kink = _kink


@external
@pure
def utilization(cash: uint256, borrows: uint256, reserves: uint256) -> uint256:
    """
    @notice borrows / (cash + borrows - reserves), scaled by 1e18
    """
    return self._utilization(cash, borrows, reserves)


@external
@view
def borrow_rate(cash: uint256, borrows: uint256, reserves: uint256) -> uint256:
    """
    @notice Per-second borrow rate (WAD) for the given market state
    """
    return self._borrow_rate(self._utilization(cash, borrows, reserves))


@external
@view
def supply_rate(
    cash: uint256, borrows: uint256, reserves: uint256, reserve_factor: uint256
) -> uint256:
    """
    @notice Per-second rate earned by suppliers (WAD):
            borrow_rate * utilization * (1 - reserve_factor)
    """
    util: uint256 = self._utilization(cash, borrows, reserves)
    rate_to_pool: uint256 = self._borrow_rate(util) * (WAD - reserve_factor) // WAD
    return rate_to_pool * util // WAD


@internal
@pure
def _utilization(cash: uint256, borrows: uint256, reserves: uint256) -> uint256:
    if borrows == 0:
        return 0
    total: uint256 = cash + borrows
    if total <= reserves:
        return WAD
    util: uint256 = borrows * WAD // (total - reserves)
    return min(util, WAD)


@internal
@view
def _borrow_rate(util: uint256) -> uint256:
    if util <= kink:
        return base_rate_per_second + util * multiplier_per_second // WAD
    normal: uint256 = base_rate_per_second + kink * multiplier_per_second // WAD
    return normal + (util - kink) * jump_multiplier_per_second // WAD
