# pragma version ~=0.4.3
"""
@title Lending Pool
@license MIT
@notice Multi-asset, over-collateralized money market.

        * Suppliers deposit tokens and receive pool shares. Shares appreciate
          against the underlying token as borrowers pay interest.
        * Borrowers borrow against the value of their supplied collateral.
        * Interest accrues per second following a pluggable interest rate
          model; a reserve factor of the interest goes to the protocol.
        * Positions whose health factor drops below 1 can be liquidated:
          a liquidator repays part of the debt and seizes collateral at a
          discount (the liquidation bonus).

        Accounting conventions
        ----------------------
        * All rates, factors, indexes and USD values are WAD (1e18) scaled.
        * Oracle prices are USD per ONE WHOLE token (1e18 scaled), so the
          USD value of `amount` base units is `amount * price / 10**decimals`.
        * The pool tracks its own `cash` per market rather than trusting
          `balanceOf`, so tokens sent directly to the contract cannot be
          used to manipulate share prices (donation / inflation attacks).
        * Rounding always favours the protocol: debt rounds up, shares
          minted on deposit round down, shares burned on withdraw round up.

        Unsupported tokens: fee-on-transfer and rebasing tokens.
"""

from ethereum.ercs import IERC20Detailed


interface IPriceOracle:
    def get_price(asset: address) -> uint256: view


interface IInterestRateModel:
    def borrow_rate(cash: uint256, borrows: uint256, reserves: uint256) -> uint256: view
    def supply_rate(
        cash: uint256, borrows: uint256, reserves: uint256, reserve_factor: uint256
    ) -> uint256: view
    def utilization(cash: uint256, borrows: uint256, reserves: uint256) -> uint256: view


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

WAD: constant(uint256) = 10**18
MAX_ASSETS: constant(uint256) = 16
MAX_DECIMALS: constant(uint8) = 36

# Hard ceiling on the per-second borrow rate (~1000% APR) so a misbehaving
# rate model can never brick accrual through overflow.
MAX_BORROW_RATE_PER_SECOND: constant(uint256) = 10 * WAD // (365 * 86400)

# Share of a position's debt that can be repaid in one liquidation ...
CLOSE_FACTOR: constant(uint256) = 5 * 10**17  # 50%
# ... unless the position is deeply underwater, then it may be fully closed.
FULL_LIQUIDATION_HF: constant(uint256) = 95 * 10**16  # 0.95

MAX_LIQUIDATION_BONUS: constant(uint256) = 25 * 10**16  # 25%


# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------

struct MarketConfig:
    listed: bool
    borrowing_enabled: bool
    unit: uint256  # 10 ** token decimals
    collateral_factor: uint256  # max LTV for borrowing (WAD)
    liquidation_threshold: uint256  # LTV at which a position is liquidatable (WAD)
    liquidation_bonus: uint256  # collateral discount for liquidators (WAD, 5e16 = 5%)
    reserve_factor: uint256  # share of interest kept by the protocol (WAD)
    supply_cap: uint256  # max total supplied, in token units (0 = no cap)
    borrow_cap: uint256  # max total borrowed, in token units (0 = no cap)
    rate_model: address


struct MarketState:
    cash: uint256  # tokens held by the pool for this market
    total_borrows: uint256  # outstanding debt incl. accrued interest
    total_reserves: uint256  # protocol-owned portion of the pool
    total_shares: uint256  # supplier shares outstanding
    borrow_index: uint256  # cumulative borrow interest index (starts at WAD)
    last_accrual: uint256  # timestamp of the last accrual


struct BorrowSnapshot:
    principal: uint256  # debt at the time of the last interaction
    index: uint256  # market borrow_index at that time


struct AccountData:
    collateral_value: uint256  # USD value of enabled collateral
    borrow_power: uint256  # sum(value * collateral_factor)
    liquidation_value: uint256  # sum(value * liquidation_threshold)
    debt_value: uint256  # USD value of all debt
    health_factor: uint256  # liquidation_value / debt_value (max uint if no debt)


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

event Deposit:
    sender: indexed(address)
    on_behalf_of: indexed(address)
    asset: indexed(address)
    amount: uint256
    shares: uint256


event Withdraw:
    user: indexed(address)
    receiver: indexed(address)
    asset: indexed(address)
    amount: uint256
    shares: uint256


event Borrow:
    user: indexed(address)
    receiver: indexed(address)
    asset: indexed(address)
    amount: uint256


event Repay:
    payer: indexed(address)
    borrower: indexed(address)
    asset: indexed(address)
    amount: uint256


event Liquidation:
    liquidator: indexed(address)
    borrower: indexed(address)
    debt_asset: address
    collateral_asset: address
    repaid: uint256
    seized_amount: uint256
    seized_shares: uint256
    received_underlying: bool


event CollateralToggled:
    user: indexed(address)
    asset: indexed(address)
    enabled: bool


event InterestAccrued:
    asset: indexed(address)
    interest: uint256
    borrow_index: uint256
    total_borrows: uint256
    total_reserves: uint256


event MarketListed:
    asset: indexed(address)
    rate_model: address


event RiskParamsUpdated:
    asset: indexed(address)
    collateral_factor: uint256
    liquidation_threshold: uint256
    liquidation_bonus: uint256


event ReserveFactorUpdated:
    asset: indexed(address)
    reserve_factor: uint256


event RateModelUpdated:
    asset: indexed(address)
    rate_model: address


event CapsUpdated:
    asset: indexed(address)
    supply_cap: uint256
    borrow_cap: uint256


event BorrowingToggled:
    asset: indexed(address)
    enabled: bool


event ReservesWithdrawn:
    asset: indexed(address)
    receiver: indexed(address)
    amount: uint256


event OracleUpdated:
    oracle: indexed(address)


event GuardianUpdated:
    guardian: indexed(address)


event PauseToggled:
    paused: bool


event OwnershipTransferStarted:
    previous_owner: indexed(address)
    new_owner: indexed(address)


event OwnershipTransferred:
    previous_owner: indexed(address)
    new_owner: indexed(address)


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

owner: public(address)
pending_owner: public(address)
guardian: public(address)
oracle: public(address)
paused: public(bool)

assets: DynArray[address, MAX_ASSETS]
markets: public(HashMap[address, MarketConfig])
market_state: HashMap[address, MarketState]

# user -> asset -> supplier shares
shares_of: public(HashMap[address, HashMap[address, uint256]])
# user -> asset -> borrow snapshot
borrow_snapshots: HashMap[address, HashMap[address, BorrowSnapshot]]
# user -> asset -> collateral switched off (default: supplied assets count as collateral)
collateral_disabled: public(HashMap[address, HashMap[address, bool]])


# ---------------------------------------------------------------------------
# Constructor
# ---------------------------------------------------------------------------

@deploy
def __init__(_oracle: address, _guardian: address):
    assert _oracle != empty(address), "zero oracle"
    self.owner = msg.sender
    self.oracle = _oracle
    self.guardian = _guardian
    log OwnershipTransferred(previous_owner=empty(address), new_owner=msg.sender)
    log OracleUpdated(oracle=_oracle)
    log GuardianUpdated(guardian=_guardian)


# ---------------------------------------------------------------------------
# User actions
# ---------------------------------------------------------------------------

@external
@nonreentrant
def deposit(asset: address, amount: uint256, on_behalf_of: address = msg.sender) -> uint256:
    """
    @notice Supply `amount` of `asset`; shares are credited to `on_behalf_of`.
    @return Number of shares minted.
    """
    assert not self.paused, "paused"
    assert amount > 0, "zero amount"
    assert on_behalf_of != empty(address), "zero address"
    cfg: MarketConfig = self._listed(asset)

    s: MarketState = self._accrue(asset)
    shares: uint256 = self._to_shares(amount, s, False)
    assert shares > 0, "zero shares"
    if cfg.supply_cap > 0:
        assert self._total_supplied(s) + amount <= cfg.supply_cap, "supply cap"

    s.cash += amount
    s.total_shares += shares
    self.market_state[asset] = s
    self.shares_of[on_behalf_of][asset] += shares

    self._transfer_in(asset, msg.sender, amount)
    log Deposit(
        sender=msg.sender, on_behalf_of=on_behalf_of, asset=asset, amount=amount, shares=shares
    )
    return shares


@external
@nonreentrant
def withdraw(asset: address, amount: uint256, receiver: address = msg.sender) -> uint256:
    """
    @notice Withdraw `amount` of `asset` (max_value(uint256) withdraws everything).
    @dev Reverts if the withdrawal would leave the caller's debt uncovered.
    @return Amount of tokens withdrawn.
    """
    assert not self.paused, "paused"
    assert amount > 0, "zero amount"
    assert receiver != empty(address), "zero address"
    self._listed(asset)

    s: MarketState = self._accrue(asset)
    balance: uint256 = self.shares_of[msg.sender][asset]
    shares: uint256 = 0
    out: uint256 = amount
    if amount == max_value(uint256):
        shares = balance
        out = self._to_amount(shares, s)
    else:
        shares = self._to_shares(amount, s, True)
    assert shares > 0 and out > 0, "zero amount"
    assert shares <= balance, "insufficient balance"
    assert out <= s.cash, "insufficient liquidity"

    s.cash -= out
    s.total_shares -= shares
    self.market_state[asset] = s
    self.shares_of[msg.sender][asset] = balance - shares

    self._require_solvent(msg.sender)

    self._transfer_out(asset, receiver, out)
    log Withdraw(user=msg.sender, receiver=receiver, asset=asset, amount=out, shares=shares)
    return out


@external
@nonreentrant
def borrow(asset: address, amount: uint256, receiver: address = msg.sender):
    """
    @notice Borrow `amount` of `asset` against the caller's collateral.
    """
    assert not self.paused, "paused"
    assert amount > 0, "zero amount"
    assert receiver != empty(address), "zero address"
    cfg: MarketConfig = self._listed(asset)
    assert cfg.borrowing_enabled, "borrowing disabled"

    s: MarketState = self._accrue(asset)
    assert amount <= s.cash, "insufficient liquidity"
    if cfg.borrow_cap > 0:
        assert s.total_borrows + amount <= cfg.borrow_cap, "borrow cap"

    debt: uint256 = self._debt_of(msg.sender, asset, s.borrow_index)
    self.borrow_snapshots[msg.sender][asset] = BorrowSnapshot(
        principal=debt + amount, index=s.borrow_index
    )
    s.total_borrows += amount
    s.cash -= amount
    self.market_state[asset] = s

    self._require_solvent(msg.sender)

    self._transfer_out(asset, receiver, amount)
    log Borrow(user=msg.sender, receiver=receiver, asset=asset, amount=amount)


@external
@nonreentrant
def repay(asset: address, amount: uint256, on_behalf_of: address = msg.sender) -> uint256:
    """
    @notice Repay up to `amount` of `on_behalf_of`'s debt in `asset`.
            Pass max_value(uint256) to repay the full debt. Works while paused.
    @return Amount actually repaid.
    """
    assert amount > 0, "zero amount"
    self._listed(asset)

    s: MarketState = self._accrue(asset)
    debt: uint256 = self._debt_of(on_behalf_of, asset, s.borrow_index)
    assert debt > 0, "no debt"
    repaid: uint256 = min(amount, debt)

    s = self._reduce_debt(on_behalf_of, asset, s, debt, repaid)
    self.market_state[asset] = s

    self._transfer_in(asset, msg.sender, repaid)
    log Repay(payer=msg.sender, borrower=on_behalf_of, asset=asset, amount=repaid)
    return repaid


@external
@nonreentrant
def set_collateral(asset: address, enabled: bool):
    """
    @notice Choose whether a supplied asset backs the caller's borrows.
    @dev Disabling reverts if it would leave existing debt uncovered.
    """
    self._listed(asset)
    self.collateral_disabled[msg.sender][asset] = not enabled
    if not enabled:
        self._require_solvent(msg.sender)
    log CollateralToggled(user=msg.sender, asset=asset, enabled=enabled)


@external
@nonreentrant
def liquidate(
    borrower: address,
    debt_asset: address,
    collateral_asset: address,
    repay_amount: uint256,
    receive_underlying: bool = False,
) -> (uint256, uint256):
    """
    @notice Repay part of an unhealthy borrower's debt and seize their
            collateral at a discount. Works while paused.
    @param borrower Account with health factor < 1
    @param debt_asset Asset to repay
    @param collateral_asset Asset to seize
    @param repay_amount Max amount of `debt_asset` to repay; capped by the
           close factor and by the available collateral.
    @param receive_underlying True: receive collateral tokens.
           False: receive pool shares (always possible, even if the
           collateral market has no free liquidity).
    @return (amount repaid, amount of collateral seized)
    """
    assert borrower != msg.sender, "self liquidation"
    assert repay_amount > 0, "zero amount"
    debt_cfg: MarketConfig = self._listed(debt_asset)
    coll_cfg: MarketConfig = self._listed(collateral_asset)
    assert coll_cfg.liquidation_threshold > 0, "not collateral"
    assert not self.collateral_disabled[borrower][collateral_asset], "not collateral"

    debt_s: MarketState = self._accrue(debt_asset)
    self._accrue(collateral_asset)

    account: AccountData = self._account_data(borrower)
    assert account.health_factor < WAD, "healthy position"

    debt: uint256 = self._debt_of(borrower, debt_asset, debt_s.borrow_index)
    assert debt > 0, "no debt"

    # --- how much may be repaid -----------------------------------------
    max_repay: uint256 = debt
    if account.health_factor >= FULL_LIQUIDATION_HF:
        max_repay = debt * CLOSE_FACTOR // WAD
        if max_repay == 0:
            max_repay = debt  # dust position
    repaid: uint256 = min(repay_amount, max_repay)

    # --- how much collateral that buys ----------------------------------
    debt_price: uint256 = self._price(debt_asset)
    coll_price: uint256 = self._price(collateral_asset)
    bonus: uint256 = WAD + coll_cfg.liquidation_bonus

    seize_value: uint256 = repaid * debt_price // debt_cfg.unit * bonus // WAD
    seized: uint256 = seize_value * coll_cfg.unit // coll_price

    coll_s: MarketState = self.market_state[collateral_asset]
    borrower_shares: uint256 = self.shares_of[borrower][collateral_asset]
    available: uint256 = self._to_amount(borrower_shares, coll_s)
    seized_shares: uint256 = 0
    if seized >= available:
        # Not enough collateral: take all of it and shrink the repayment
        # to the debt it is worth (rounded up, in favour of the protocol).
        seized = available
        seized_shares = borrower_shares
        coll_value: uint256 = seized * coll_price // coll_cfg.unit
        repaid = min(
            self._mul_div_up(coll_value * WAD // bonus, debt_cfg.unit, debt_price), repaid
        )
    else:
        seized_shares = self._to_shares(seized, coll_s, False)
    assert repaid > 0 and seized_shares > 0, "nothing to liquidate"

    # --- effects: debt side ---------------------------------------------
    debt_s = self._reduce_debt(borrower, debt_asset, debt_s, debt, repaid)
    self.market_state[debt_asset] = debt_s

    # --- effects: collateral side (re-read: may be the same market) -----
    coll_s = self.market_state[collateral_asset]
    self.shares_of[borrower][collateral_asset] = borrower_shares - seized_shares
    out: uint256 = 0
    if receive_underlying:
        out = self._to_amount(seized_shares, coll_s)
        assert out <= coll_s.cash, "insufficient liquidity"
        coll_s.cash -= out
        coll_s.total_shares -= seized_shares
        self.market_state[collateral_asset] = coll_s
    else:
        self.shares_of[msg.sender][collateral_asset] += seized_shares

    # --- interactions ---------------------------------------------------
    self._transfer_in(debt_asset, msg.sender, repaid)
    if receive_underlying:
        self._transfer_out(collateral_asset, msg.sender, out)

    log Liquidation(
        liquidator=msg.sender,
        borrower=borrower,
        debt_asset=debt_asset,
        collateral_asset=collateral_asset,
        repaid=repaid,
        seized_amount=seized,
        seized_shares=seized_shares,
        received_underlying=receive_underlying,
    )
    return repaid, seized


@external
@nonreentrant
def accrue_interest(asset: address):
    """
    @notice Bring a market's interest accounting up to date. Permissionless.
    """
    self._listed(asset)
    self._accrue(asset)


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------

@external
def list_market(
    asset: address,
    rate_model: address,
    collateral_factor: uint256,
    liquidation_threshold: uint256,
    liquidation_bonus: uint256,
    reserve_factor: uint256,
):
    self._only_owner()
    assert not self.markets[asset].listed, "already listed"
    assert len(self.assets) < MAX_ASSETS, "too many markets"
    assert asset.is_contract, "asset not contract"
    assert rate_model.is_contract, "model not contract"
    self._validate_risk(collateral_factor, liquidation_threshold, liquidation_bonus)
    assert reserve_factor <= WAD, "reserve factor > 100%"

    decimals: uint8 = staticcall IERC20Detailed(asset).decimals()
    assert decimals <= MAX_DECIMALS, "too many decimals"

    self.markets[asset] = MarketConfig(
        listed=True,
        borrowing_enabled=True,
        unit=pow_mod256(10, convert(decimals, uint256)),
        collateral_factor=collateral_factor,
        liquidation_threshold=liquidation_threshold,
        liquidation_bonus=liquidation_bonus,
        reserve_factor=reserve_factor,
        supply_cap=0,
        borrow_cap=0,
        rate_model=rate_model,
    )
    self.market_state[asset] = MarketState(
        cash=0,
        total_borrows=0,
        total_reserves=0,
        total_shares=0,
        borrow_index=WAD,
        last_accrual=block.timestamp,
    )
    self.assets.append(asset)

    log MarketListed(asset=asset, rate_model=rate_model)
    log RiskParamsUpdated(
        asset=asset,
        collateral_factor=collateral_factor,
        liquidation_threshold=liquidation_threshold,
        liquidation_bonus=liquidation_bonus,
    )
    log ReserveFactorUpdated(asset=asset, reserve_factor=reserve_factor)


@external
def set_risk_params(
    asset: address,
    collateral_factor: uint256,
    liquidation_threshold: uint256,
    liquidation_bonus: uint256,
):
    self._only_owner()
    self._listed(asset)
    self._validate_risk(collateral_factor, liquidation_threshold, liquidation_bonus)
    self.markets[asset].collateral_factor = collateral_factor
    self.markets[asset].liquidation_threshold = liquidation_threshold
    self.markets[asset].liquidation_bonus = liquidation_bonus
    log RiskParamsUpdated(
        asset=asset,
        collateral_factor=collateral_factor,
        liquidation_threshold=liquidation_threshold,
        liquidation_bonus=liquidation_bonus,
    )


@external
@nonreentrant
def set_reserve_factor(asset: address, reserve_factor: uint256):
    self._only_owner()
    self._listed(asset)
    assert reserve_factor <= WAD, "reserve factor > 100%"
    self._accrue(asset)  # settle interest under the old factor first
    self.markets[asset].reserve_factor = reserve_factor
    log ReserveFactorUpdated(asset=asset, reserve_factor=reserve_factor)


@external
@nonreentrant
def set_rate_model(asset: address, rate_model: address):
    self._only_owner()
    self._listed(asset)
    assert rate_model.is_contract, "model not contract"
    self._accrue(asset)  # settle interest under the old model first
    self.markets[asset].rate_model = rate_model
    log RateModelUpdated(asset=asset, rate_model=rate_model)


@external
def set_caps(asset: address, supply_cap: uint256, borrow_cap: uint256):
    self._only_owner()
    self._listed(asset)
    self.markets[asset].supply_cap = supply_cap
    self.markets[asset].borrow_cap = borrow_cap
    log CapsUpdated(asset=asset, supply_cap=supply_cap, borrow_cap=borrow_cap)


@external
def set_borrowing_enabled(asset: address, enabled: bool):
    self._only_owner()
    self._listed(asset)
    self.markets[asset].borrowing_enabled = enabled
    log BorrowingToggled(asset=asset, enabled=enabled)


@external
@nonreentrant
def withdraw_reserves(asset: address, amount: uint256, receiver: address):
    self._only_owner()
    self._listed(asset)
    assert receiver != empty(address), "zero address"
    s: MarketState = self._accrue(asset)
    assert amount <= s.total_reserves, "exceeds reserves"
    assert amount <= s.cash, "insufficient liquidity"
    s.total_reserves -= amount
    s.cash -= amount
    self.market_state[asset] = s
    self._transfer_out(asset, receiver, amount)
    log ReservesWithdrawn(asset=asset, receiver=receiver, amount=amount)


@external
def set_oracle(new_oracle: address):
    self._only_owner()
    assert new_oracle != empty(address), "zero oracle"
    self.oracle = new_oracle
    log OracleUpdated(oracle=new_oracle)


@external
def set_guardian(new_guardian: address):
    self._only_owner()
    self.guardian = new_guardian
    log GuardianUpdated(guardian=new_guardian)


@external
def pause():
    """
    @notice Halt deposits, withdrawals and borrows. Repayments and
            liquidations stay open so the pool can remain solvent.
    """
    assert msg.sender == self.owner or msg.sender == self.guardian, "not authorized"
    self.paused = True
    log PauseToggled(paused=True)


@external
def unpause():
    self._only_owner()
    self.paused = False
    log PauseToggled(paused=False)


@external
def transfer_ownership(new_owner: address):
    """
    @notice Start a two-step ownership transfer.
    """
    self._only_owner()
    self.pending_owner = new_owner
    log OwnershipTransferStarted(previous_owner=self.owner, new_owner=new_owner)


@external
def accept_ownership():
    assert msg.sender == self.pending_owner, "not pending owner"
    log OwnershipTransferred(previous_owner=self.owner, new_owner=msg.sender)
    self.owner = msg.sender
    self.pending_owner = empty(address)


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------

@external
@view
def get_assets() -> DynArray[address, MAX_ASSETS]:
    return self.assets


@external
@view
def market(asset: address) -> MarketState:
    """
    @notice Market state with interest accrued up to the current block.
    """
    return self._current(asset)


@external
@view
def exchange_rate(asset: address) -> uint256:
    """
    @notice Underlying tokens per share, WAD-scaled.
    """
    s: MarketState = self._current(asset)
    if s.total_shares == 0:
        return WAD
    return self._total_supplied(s) * WAD // s.total_shares


@external
@view
def supply_balance(user: address, asset: address) -> uint256:
    """
    @notice Tokens `user` could redeem from `asset`'s market (ignoring liquidity).
    """
    return self._to_amount(self.shares_of[user][asset], self._current(asset))


@external
@view
def debt_balance(user: address, asset: address) -> uint256:
    return self._debt_of(user, asset, self._current(asset).borrow_index)


@external
@view
def account_data(user: address) -> AccountData:
    return self._account_data(user)


@external
@view
def health_factor(user: address) -> uint256:
    return self._account_data(user).health_factor


@external
@view
def available_to_borrow(user: address, asset: address) -> uint256:
    """
    @notice Max amount of `asset` `user` can borrow right now.
    """
    cfg: MarketConfig = self.markets[asset]
    if not cfg.listed or not cfg.borrowing_enabled:
        return 0
    data: AccountData = self._account_data(user)
    if data.borrow_power <= data.debt_value:
        return 0
    amount: uint256 = (data.borrow_power - data.debt_value) * cfg.unit // self._price(asset)
    s: MarketState = self._current(asset)
    amount = min(amount, s.cash)
    if cfg.borrow_cap > 0:
        if s.total_borrows >= cfg.borrow_cap:
            return 0
        amount = min(amount, cfg.borrow_cap - s.total_borrows)
    return amount


@external
@view
def utilization(asset: address) -> uint256:
    s: MarketState = self._current(asset)
    return staticcall IInterestRateModel(self.markets[asset].rate_model).utilization(
        s.cash, s.total_borrows, s.total_reserves
    )


@external
@view
def borrow_rate_per_second(asset: address) -> uint256:
    s: MarketState = self._current(asset)
    return min(
        staticcall IInterestRateModel(self.markets[asset].rate_model).borrow_rate(
            s.cash, s.total_borrows, s.total_reserves
        ),
        MAX_BORROW_RATE_PER_SECOND,
    )


@external
@view
def supply_rate_per_second(asset: address) -> uint256:
    s: MarketState = self._current(asset)
    cfg: MarketConfig = self.markets[asset]
    return staticcall IInterestRateModel(cfg.rate_model).supply_rate(
        s.cash, s.total_borrows, s.total_reserves, cfg.reserve_factor
    )


# ---------------------------------------------------------------------------
# Internal: interest
# ---------------------------------------------------------------------------

@internal
@view
def _current(asset: address) -> MarketState:
    """
    @dev Market state with interest accrued to `block.timestamp`, without
         writing to storage. Uses simple interest over the elapsed period,
         compounded at every accrual (Compound-style).
    """
    s: MarketState = self.market_state[asset]
    if s.last_accrual == block.timestamp:
        return s
    elapsed: uint256 = block.timestamp - s.last_accrual
    s.last_accrual = block.timestamp
    if s.total_borrows == 0:
        return s

    cfg: MarketConfig = self.markets[asset]
    rate: uint256 = staticcall IInterestRateModel(cfg.rate_model).borrow_rate(
        s.cash, s.total_borrows, s.total_reserves
    )
    factor: uint256 = min(rate, MAX_BORROW_RATE_PER_SECOND) * elapsed
    interest: uint256 = s.total_borrows * factor // WAD
    s.total_borrows += interest
    s.total_reserves += interest * cfg.reserve_factor // WAD
    s.borrow_index += s.borrow_index * factor // WAD
    return s


@internal
def _accrue(asset: address) -> MarketState:
    old_borrows: uint256 = self.market_state[asset].total_borrows
    s: MarketState = self._current(asset)
    self.market_state[asset] = s
    if s.total_borrows > old_borrows:
        log InterestAccrued(
            asset=asset,
            interest=s.total_borrows - old_borrows,
            borrow_index=s.borrow_index,
            total_borrows=s.total_borrows,
            total_reserves=s.total_reserves,
        )
    return s


# ---------------------------------------------------------------------------
# Internal: accounting
# ---------------------------------------------------------------------------

@internal
@pure
def _mul_div_up(a: uint256, b: uint256, c: uint256) -> uint256:
    product: uint256 = a * b
    if product == 0:
        return 0
    return (product - 1) // c + 1


@internal
@pure
def _total_supplied(s: MarketState) -> uint256:
    """
    @dev Underlying owned by suppliers: cash + borrows - reserves.
    """
    return s.cash + s.total_borrows - s.total_reserves


@internal
@pure
def _to_shares(amount: uint256, s: MarketState, round_up: bool) -> uint256:
    if s.total_shares == 0:
        return amount
    supplied: uint256 = s.cash + s.total_borrows - s.total_reserves
    if round_up:
        return self._mul_div_up(amount, s.total_shares, supplied)
    return amount * s.total_shares // supplied


@internal
@pure
def _to_amount(shares: uint256, s: MarketState) -> uint256:
    if s.total_shares == 0:
        return 0
    return shares * (s.cash + s.total_borrows - s.total_reserves) // s.total_shares


@internal
@view
def _debt_of(user: address, asset: address, borrow_index: uint256) -> uint256:
    snap: BorrowSnapshot = self.borrow_snapshots[user][asset]
    if snap.principal == 0:
        return 0
    return self._mul_div_up(snap.principal, borrow_index, snap.index)


@internal
def _reduce_debt(
    user: address, asset: address, s: MarketState, debt: uint256, amount: uint256
) -> MarketState:
    remaining: uint256 = debt - amount
    if remaining == 0:
        self.borrow_snapshots[user][asset] = empty(BorrowSnapshot)
    else:
        self.borrow_snapshots[user][asset] = BorrowSnapshot(
            principal=remaining, index=s.borrow_index
        )
    result: MarketState = s
    # Individual debts round up, so their sum can exceed total_borrows by dust.
    result.total_borrows -= min(amount, result.total_borrows)
    result.cash += amount
    return result


# ---------------------------------------------------------------------------
# Internal: risk
# ---------------------------------------------------------------------------

@internal
@view
def _price(asset: address) -> uint256:
    price: uint256 = staticcall IPriceOracle(self.oracle).get_price(asset)
    assert price > 0, "invalid price"
    return price


@internal
@view
def _account_data(user: address) -> AccountData:
    data: AccountData = empty(AccountData)
    for asset: address in self.assets:
        shares: uint256 = self.shares_of[user][asset]
        snap: BorrowSnapshot = self.borrow_snapshots[user][asset]
        is_collateral: bool = shares > 0 and not self.collateral_disabled[user][asset]
        if not is_collateral and snap.principal == 0:
            continue

        cfg: MarketConfig = self.markets[asset]
        s: MarketState = self._current(asset)
        price: uint256 = self._price(asset)

        if is_collateral:
            value: uint256 = self._to_amount(shares, s) * price // cfg.unit
            data.collateral_value += value
            data.borrow_power += value * cfg.collateral_factor // WAD
            data.liquidation_value += value * cfg.liquidation_threshold // WAD
        if snap.principal > 0:
            debt: uint256 = self._mul_div_up(snap.principal, s.borrow_index, snap.index)
            data.debt_value += self._mul_div_up(debt, price, cfg.unit)

    if data.debt_value == 0:
        data.health_factor = max_value(uint256)
    else:
        data.health_factor = data.liquidation_value * WAD // data.debt_value
    return data


@internal
@view
def _has_debt(user: address) -> bool:
    for asset: address in self.assets:
        if self.borrow_snapshots[user][asset].principal > 0:
            return True
    return False


@internal
@view
def _require_solvent(user: address):
    """
    @dev Debt must stay within borrow power (collateral_factor based, which
         is stricter than the liquidation threshold).
    """
    if not self._has_debt(user):
        return
    data: AccountData = self._account_data(user)
    assert data.debt_value <= data.borrow_power, "insufficient collateral"


@internal
@pure
def _validate_risk(collateral_factor: uint256, liquidation_threshold: uint256, bonus: uint256):
    assert liquidation_threshold < WAD, "threshold >= 100%"
    assert collateral_factor <= liquidation_threshold, "factor > threshold"
    assert bonus <= MAX_LIQUIDATION_BONUS, "bonus too high"
    # Seizing collateral at a bonus must not seize more than backs the debt,
    # otherwise every liquidation would make the position worse.
    assert liquidation_threshold * (WAD + bonus) // WAD <= WAD, "threshold * bonus > 100%"


# ---------------------------------------------------------------------------
# Internal: auth & tokens
# ---------------------------------------------------------------------------

@internal
@view
def _only_owner():
    assert msg.sender == self.owner, "not owner"


@internal
@view
def _listed(asset: address) -> MarketConfig:
    cfg: MarketConfig = self.markets[asset]
    assert cfg.listed, "market not listed"
    return cfg


@internal
def _transfer_in(token: address, sender: address, amount: uint256):
    """
    @dev transferFrom that tolerates tokens which return no value.
    """
    response: Bytes[32] = raw_call(
        token,
        abi_encode(
            sender, self, amount, method_id=method_id("transferFrom(address,address,uint256)")
        ),
        max_outsize=32,
    )
    if len(response) > 0:
        assert abi_decode(response, bool), "transferFrom failed"


@internal
def _transfer_out(token: address, receiver: address, amount: uint256):
    """
    @dev transfer that tolerates tokens which return no value.
    """
    response: Bytes[32] = raw_call(
        token,
        abi_encode(receiver, amount, method_id=method_id("transfer(address,uint256)")),
        max_outsize=32,
    )
    if len(response) > 0:
        assert abi_decode(response, bool), "transfer failed"
