import boa
import pytest

from conftest import MAX_UINT, RISK, WAD, fund, path


def test_initial_state(pool, owner, guardian, oracle, tokens, rate_model):
    assert pool.owner() == owner
    assert pool.guardian() == guardian
    assert pool.oracle() == oracle.address
    assert not pool.paused()
    assert list(pool.get_assets()) == [t.address for t in tokens.values()]


def test_market_config(pool, usdc, weth, rate_model):
    cfg = pool.markets(usdc.address)
    cf, lt, bonus, rf = RISK["usdc"]
    # (listed, borrowing_enabled, unit, cf, lt, bonus, rf, supply_cap, borrow_cap, rate_model)
    assert tuple(cfg) == (True, True, 10**6, cf, lt, bonus, rf, 0, 0, rate_model.address)
    assert pool.markets(weth.address)[2] == 10**18


def test_list_market_only_owner(pool, token_deployer, rate_model, alice):
    t = token_deployer.deploy("X", "X", 18)
    with boa.reverts("not owner"):
        pool.list_market(t.address, rate_model.address, 0, 0, 0, 0, sender=alice)


def test_list_market_twice(pool, usdc, rate_model):
    with boa.reverts("already listed"):
        pool.list_market(usdc.address, rate_model.address, 0, 0, 0, 0)


def test_list_market_requires_contracts(pool, rate_model, alice, token_deployer):
    with boa.reverts("asset not contract"):
        pool.list_market(alice, rate_model.address, 0, 0, 0, 0)
    t = token_deployer.deploy("X", "X", 18)
    with boa.reverts("model not contract"):
        pool.list_market(t.address, alice, 0, 0, 0, 0)


def test_max_markets(pool, token_deployer, rate_model):
    for i in range(16 - 3):
        t = token_deployer.deploy("X", "X", 18)
        pool.list_market(t.address, rate_model.address, 0, 0, 0, 0)
    t = token_deployer.deploy("X", "X", 18)
    with boa.reverts("too many markets"):
        pool.list_market(t.address, rate_model.address, 0, 0, 0, 0)


@pytest.mark.parametrize(
    "cf,lt,bonus,reason",
    [
        (50 * 10**16, WAD, 0, "threshold >= 100%"),
        (90 * 10**16, 80 * 10**16, 0, "factor > threshold"),
        (50 * 10**16, 60 * 10**16, 30 * 10**16, "bonus too high"),
        (90 * 10**16, 95 * 10**16, 10 * 10**16, "threshold * bonus > 100%"),
    ],
)
def test_invalid_risk_params(pool, usdc, cf, lt, bonus, reason):
    with boa.reverts(reason):
        pool.set_risk_params(usdc.address, cf, lt, bonus)


def test_set_risk_params(pool, usdc):
    pool.set_risk_params(usdc.address, 50 * 10**16, 60 * 10**16, 8 * 10**16)
    cfg = pool.markets(usdc.address)
    assert (cfg[3], cfg[4], cfg[5]) == (50 * 10**16, 60 * 10**16, 8 * 10**16)


def test_reserve_factor_bounds(pool, usdc):
    with boa.reverts("reserve factor > 100%"):
        pool.set_reserve_factor(usdc.address, WAD + 1)
    pool.set_reserve_factor(usdc.address, WAD)
    assert pool.markets(usdc.address)[6] == WAD


def test_set_rate_model(pool, usdc, alice):
    new_model = boa.load(path("JumpRateModel.vy"), 0, 0, 0, WAD)
    with boa.reverts("not owner"):
        pool.set_rate_model(usdc.address, new_model.address, sender=alice)
    pool.set_rate_model(usdc.address, new_model.address)
    assert pool.markets(usdc.address)[9] == new_model.address


def test_unlisted_market(pool, token_deployer, alice):
    t = token_deployer.deploy("X", "X", 18)
    fund(t, alice, 100, pool)
    with boa.reverts("market not listed"):
        pool.deposit(t.address, 100, sender=alice)


def test_set_oracle(pool, alice):
    with boa.reverts("not owner"):
        pool.set_oracle(alice, sender=alice)
    with boa.reverts("zero oracle"):
        pool.set_oracle("0x" + "00" * 20)
    pool.set_oracle(alice)
    assert pool.oracle() == alice


# --- pause -------------------------------------------------------------------


def test_guardian_can_pause_only_owner_unpauses(pool, guardian, alice):
    with boa.reverts("not authorized"):
        pool.pause(sender=alice)
    pool.pause(sender=guardian)
    assert pool.paused()
    with boa.reverts("not owner"):
        pool.unpause(sender=guardian)
    pool.unpause()
    assert not pool.paused()


def test_pause_blocks_deposit_withdraw_borrow(pool, usdc, weth, alice, liquidity, fund_and_deposit):
    fund_and_deposit(weth, alice, 10 * 10**18)
    pool.pause()
    with boa.reverts("paused"):
        pool.deposit(weth.address, 1, sender=alice)
    with boa.reverts("paused"):
        pool.withdraw(weth.address, 1, sender=alice)
    with boa.reverts("paused"):
        pool.borrow(usdc.address, 1, sender=alice)


def test_repay_works_while_paused(pool, usdc, weth, alice, liquidity, fund_and_deposit):
    fund_and_deposit(weth, alice, 10 * 10**18)
    pool.borrow(usdc.address, 1_000 * 10**6, sender=alice)
    pool.pause()
    usdc.approve(pool.address, MAX_UINT, sender=alice)
    pool.repay(usdc.address, MAX_UINT, sender=alice)
    assert pool.debt_balance(alice, usdc.address) == 0


# --- ownership -----------------------------------------------------------------


def test_two_step_ownership(pool, owner, alice, bob):
    with boa.reverts("not owner"):
        pool.transfer_ownership(alice, sender=alice)
    pool.transfer_ownership(alice)
    assert pool.owner() == owner
    assert pool.pending_owner() == alice
    with boa.reverts("not pending owner"):
        pool.accept_ownership(sender=bob)
    pool.accept_ownership(sender=alice)
    assert pool.owner() == alice
    assert pool.pending_owner() == "0x" + "00" * 20
    with boa.reverts("not owner"):
        pool.set_guardian(bob)  # old owner lost rights
    pool.set_guardian(bob, sender=alice)
    assert pool.guardian() == bob


# --- caps & toggles ------------------------------------------------------------------


def test_supply_cap(pool, usdc, alice):
    pool.set_caps(usdc.address, 1_000 * 10**6, 0)
    fund(usdc, alice, 2_000 * 10**6, pool)
    pool.deposit(usdc.address, 600 * 10**6, sender=alice)
    with boa.reverts("supply cap"):
        pool.deposit(usdc.address, 401 * 10**6, sender=alice)
    pool.deposit(usdc.address, 400 * 10**6, sender=alice)


def test_borrow_cap(pool, usdc, weth, alice, liquidity, fund_and_deposit):
    pool.set_caps(usdc.address, 0, 500 * 10**6)
    fund_and_deposit(weth, alice, 10 * 10**18)
    with boa.reverts("borrow cap"):
        pool.borrow(usdc.address, 501 * 10**6, sender=alice)
    pool.borrow(usdc.address, 500 * 10**6, sender=alice)
    assert pool.available_to_borrow(alice, usdc.address) == 0


def test_borrowing_disabled(pool, usdc, weth, alice, liquidity, fund_and_deposit):
    fund_and_deposit(weth, alice, 10 * 10**18)
    pool.set_borrowing_enabled(usdc.address, False)
    with boa.reverts("borrowing disabled"):
        pool.borrow(usdc.address, 1, sender=alice)
    assert pool.available_to_borrow(alice, usdc.address) == 0
    pool.set_borrowing_enabled(usdc.address, True)
    pool.borrow(usdc.address, 1, sender=alice)
