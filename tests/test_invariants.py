"""
Stateful fuzzing: hypothesis drives random sequences of user actions, time
jumps and price moves against a fresh pool, and checks accounting
invariants after every step.
"""

import os

import boa
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule

from conftest import (
    DECIMALS,
    MAX_UINT,
    PRICES,
    RATE_PARAMS,
    RISK,
    WAD,
    YEAR,
    market_state,
    path,
)

SYMS = ("usdc", "weth", "wbtc")
N_USERS = 4

_deployers = {}


def deployer(name):
    """Compile each contract once; deployments are fresh every run."""
    if name not in _deployers:
        _deployers[name] = boa.load_partial(path(*name.split("/")))
    return _deployers[name]


def world():
    """Deploy a fresh, fully configured pool (called inside each run's anchor)."""
    tokens = {s: deployer("mocks/MockERC20.vy").deploy(s, s, DECIMALS[s]) for s in SYMS}
    p = RATE_PARAMS
    model = deployer("JumpRateModel.vy").deploy(p["base"], p["multiplier"], p["jump"], p["kink"])
    oracle = deployer("SimplePriceOracle.vy").deploy(0)
    pool = deployer("LendingPool.vy").deploy(oracle.address, boa.env.generate_address())
    for s, t in tokens.items():
        oracle.set_price(t.address, PRICES[s])
        pool.list_market(t.address, model.address, *RISK[s])
    users = [boa.env.generate_address(f"user{i}") for i in range(N_USERS)]
    liquidator = boa.env.generate_address("fuzz-liquidator")
    for t in tokens.values():
        for u in users + [liquidator]:
            t.mint(u, 10**40)
            t.approve(pool.address, MAX_UINT, sender=u)
    return dict(tokens=tokens, oracle=oracle, pool=pool, users=users, liquidator=liquidator)


user_idx = st.integers(min_value=0, max_value=N_USERS - 1)
sym = st.sampled_from(SYMS)
# fraction of something, in basis points
bps = st.integers(min_value=1, max_value=10_000)


class LendingMachine(RuleBasedStateMachine):
    @initialize()
    def setup(self):
        self._anchor = boa.env.anchor()
        self._anchor.__enter__()
        w = world()
        self.pool = w["pool"]
        self.tokens = w["tokens"]
        self.oracle = w["oracle"]
        self.users = w["users"]
        self.liquidator = w["liquidator"]

    def teardown(self):
        if hasattr(self, "_anchor"):
            self._anchor.__exit__(None, None, None)

    def _try(self, fn, *args, **kwargs):
        """Actions may legitimately revert (e.g. insufficient collateral)."""
        try:
            fn(*args, **kwargs)
            return True
        except boa.BoaError:
            return False

    # --- rules ---------------------------------------------------------------------

    @rule(u=user_idx, s=sym, units=st.integers(min_value=1, max_value=1_000_000))
    def deposit(self, u, s, units):
        amount = units * 10 ** DECIMALS[s] // 100
        self._try(self.pool.deposit, self.tokens[s].address, amount, sender=self.users[u])

    @rule(u=user_idx, s=sym, frac=bps, everything=st.booleans())
    def withdraw(self, u, s, frac, everything):
        user = self.users[u]
        bal = self.pool.supply_balance(user, self.tokens[s].address)
        amount = MAX_UINT if everything else bal * frac // 10_000
        if amount == 0:
            return
        if self._try(self.pool.withdraw, self.tokens[s].address, amount, sender=user):
            self._assert_within_borrow_power(user)

    @rule(u=user_idx, s=sym, frac=bps)
    def borrow(self, u, s, frac):
        user = self.users[u]
        t = self.tokens[s].address
        amount = self.pool.available_to_borrow(user, t) * frac // 10_000
        if amount == 0:
            return
        # available_to_borrow is exact: a borrow within it must succeed.
        self.pool.borrow(t, amount, sender=user)
        self._assert_within_borrow_power(user)

    @rule(u=user_idx, s=sym, frac=bps)
    def repay(self, u, s, frac):
        user = self.users[u]
        t = self.tokens[s].address
        debt = self.pool.debt_balance(user, t)
        if debt == 0:
            return
        amount = max(debt * frac // 10_000, 1)
        hf_before = self.pool.health_factor(user)
        self.pool.repay(t, amount, sender=user)
        assert self.pool.debt_balance(user, t) == debt - min(amount, debt)
        assert self.pool.health_factor(user) >= hf_before

    @rule(seconds=st.integers(min_value=1, max_value=YEAR))
    def time_passes(self, seconds):
        boa.env.time_travel(seconds=seconds)

    @rule(s=st.sampled_from(("weth", "wbtc")), pct=st.integers(min_value=50, max_value=150))
    def price_moves(self, s, pct):
        t = self.tokens[s].address
        new_price = self.oracle.get_price(t) * pct // 100
        if new_price > 0:
            self.oracle.set_price(t, new_price)

    @rule(u=user_idx, debt_s=sym, coll_s=sym, frac=bps, underlying=st.booleans())
    def liquidate(self, u, debt_s, coll_s, frac, underlying):
        user = self.users[u]
        if self.pool.health_factor(user) >= WAD:
            return
        d, c = self.tokens[debt_s].address, self.tokens[coll_s].address
        debt = self.pool.debt_balance(user, d)
        if debt == 0:
            return
        amount = max(debt * frac // 10_000, 1)
        self._try(self.pool.liquidate, user, d, c, amount, underlying, sender=self.liquidator)

    # --- invariants ----------------------------------------------------------------

    def _assert_within_borrow_power(self, user):
        data = self.pool.account_data(user)
        assert data[3] <= data[1], "debt exceeds borrow power after a risk-increasing action"

    @invariant()
    def accounting(self):
        if not hasattr(self, "pool"):
            return
        for s, token in self.tokens.items():
            st_ = market_state(self.pool, token)
            # 1. internal cash is backed by real tokens
            assert token.balanceOf(self.pool.address) == st_["cash"]
            # 2. reserves are always covered by pool assets
            assert st_["cash"] + st_["total_borrows"] >= st_["total_reserves"]
            # 3. suppliers' claims never exceed what the pool owns for them
            supplied = st_["cash"] + st_["total_borrows"] - st_["total_reserves"]
            claims = sum(self.pool.supply_balance(u, token.address) for u in self.users)
            claims += self.pool.supply_balance(self.liquidator, token.address)
            assert claims <= supplied
            # 4. individual debts add up to the market total (up to rounding)
            debts = sum(self.pool.debt_balance(u, token.address) for u in self.users)
            assert abs(debts - st_["total_borrows"]) <= N_USERS * 2 + debts // 10**15
            # 5. the borrow index never decreases below its start
            assert st_["borrow_index"] >= WAD


LendingMachine.TestCase.settings = settings(
    # Raise for deeper runs, e.g. FUZZ_EXAMPLES=500 pytest tests/test_invariants.py
    max_examples=int(os.environ.get("FUZZ_EXAMPLES", 25)),
    stateful_step_count=int(os.environ.get("FUZZ_STEPS", 30)),
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
TestLendingInvariants = LendingMachine.TestCase
