import os

import boa
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONTRACTS = os.path.join(ROOT, "contracts")

WAD = 10**18
YEAR = 365 * 86400
MAX_UINT = 2**256 - 1

# Rate model: 2% base, 20% slope up to an 80% kink, 300% slope above it.
RATE_PARAMS = dict(base=2 * 10**16, multiplier=20 * 10**16, jump=300 * 10**16, kink=80 * 10**16)

# Risk parameters per market: (collateral_factor, liquidation_threshold, bonus, reserve_factor)
RISK = {
    "usdc": (80 * 10**16, 85 * 10**16, 5 * 10**16, 10 * 10**16),
    "weth": (75 * 10**16, 80 * 10**16, 5 * 10**16, 15 * 10**16),
    "wbtc": (70 * 10**16, 75 * 10**16, 10 * 10**16, 20 * 10**16),
}

PRICES = {"usdc": 1 * WAD, "weth": 2_000 * WAD, "wbtc": 40_000 * WAD}
DECIMALS = {"usdc": 6, "weth": 18, "wbtc": 8}


def path(*parts):
    return os.path.join(CONTRACTS, *parts)


@pytest.fixture(autouse=True)
def isolate():
    """Roll back every state change a test makes."""
    with boa.env.anchor():
        yield


@pytest.fixture(scope="session")
def owner():
    return boa.env.eoa


@pytest.fixture(scope="session")
def guardian():
    return boa.env.generate_address("guardian")


@pytest.fixture(scope="session")
def alice():
    return boa.env.generate_address("alice")


@pytest.fixture(scope="session")
def bob():
    return boa.env.generate_address("bob")


@pytest.fixture(scope="session")
def carol():
    return boa.env.generate_address("carol")


@pytest.fixture(scope="session")
def liquidator():
    return boa.env.generate_address("liquidator")


@pytest.fixture(scope="session")
def token_deployer():
    return boa.load_partial(path("mocks", "MockERC20.vy"))


@pytest.fixture(scope="session")
def tokens(token_deployer):
    return {
        sym: token_deployer.deploy(sym.upper(), sym.upper(), DECIMALS[sym])
        for sym in ("usdc", "weth", "wbtc")
    }


@pytest.fixture(scope="session")
def usdc(tokens):
    return tokens["usdc"]


@pytest.fixture(scope="session")
def weth(tokens):
    return tokens["weth"]


@pytest.fixture(scope="session")
def wbtc(tokens):
    return tokens["wbtc"]


@pytest.fixture(scope="session")
def rate_model():
    p = RATE_PARAMS
    return boa.load(path("JumpRateModel.vy"), p["base"], p["multiplier"], p["jump"], p["kink"])


@pytest.fixture(scope="session")
def oracle(tokens):
    o = boa.load(path("SimplePriceOracle.vy"), 0)  # no staleness check by default
    for sym, t in tokens.items():
        o.set_price(t.address, PRICES[sym])
    return o


@pytest.fixture(scope="session")
def pool(oracle, guardian, tokens, rate_model):
    p = boa.load(path("LendingPool.vy"), oracle.address, guardian)
    for sym, t in tokens.items():
        cf, lt, bonus, rf = RISK[sym]
        p.list_market(t.address, rate_model.address, cf, lt, bonus, rf)
    return p


def fund(token, user, amount, spender):
    """Mint `amount` to `user` and approve `spender` for unlimited spending."""
    token.mint(user, amount)
    token.approve(spender.address, MAX_UINT, sender=user)


@pytest.fixture
def fund_and_deposit(pool):
    def _do(token, user, amount):
        fund(token, user, amount, pool)
        pool.deposit(token.address, amount, sender=user)

    return _do


@pytest.fixture
def liquidity(pool, usdc, weth, wbtc, carol, fund_and_deposit):
    """Carol supplies deep liquidity to every market so others can borrow."""
    fund_and_deposit(usdc, carol, 1_000_000 * 10**6)
    fund_and_deposit(weth, carol, 1_000 * 10**18)
    fund_and_deposit(wbtc, carol, 50 * 10**8)


MARKET_FIELDS = ("cash", "total_borrows", "total_reserves", "total_shares", "borrow_index", "last_accrual")
ACCOUNT_FIELDS = ("collateral_value", "borrow_power", "liquidation_value", "debt_value", "health_factor")


def market_state(pool, token):
    return dict(zip(MARKET_FIELDS, tuple(pool.market(token.address))))


def account(pool, user):
    return dict(zip(ACCOUNT_FIELDS, tuple(pool.account_data(user))))


def value(sym, amount):
    """USD value (WAD) of `amount` base units at the default price."""
    return amount * PRICES[sym] // 10 ** DECIMALS[sym]
