import boa

from conftest import MAX_UINT, RISK, account, fund, market_state, value

ETH = 10**18
USDC = 10**6
BTC = 10**8


def test_borrow_within_collateral_factor(pool, usdc, weth, alice, liquidity, fund_and_deposit):
    fund_and_deposit(weth, alice, 10 * ETH)  # $20,000 of collateral, 75% LTV
    pool.borrow(usdc.address, 15_000 * USDC, sender=alice)
    assert usdc.balanceOf(alice) == 15_000 * USDC
    assert pool.debt_balance(alice, usdc.address) == 15_000 * USDC

    acct = account(pool, alice)
    assert acct["collateral_value"] == value("weth", 10 * ETH)
    assert acct["borrow_power"] == value("weth", 10 * ETH) * RISK["weth"][0] // 10**18
    assert acct["debt_value"] == value("usdc", 15_000 * USDC)
    # HF = 20,000 * 0.80 / 15,000
    assert acct["health_factor"] == 16_000 * 10**18 // 15_000


def test_borrow_above_collateral_factor_reverts(pool, usdc, weth, alice, liquidity, fund_and_deposit):
    fund_and_deposit(weth, alice, 10 * ETH)
    with boa.reverts("insufficient collateral"):
        pool.borrow(usdc.address, 15_000 * USDC + 1, sender=alice)


def test_available_to_borrow_is_exact(pool, usdc, weth, alice, liquidity, fund_and_deposit):
    fund_and_deposit(weth, alice, 1 * ETH)
    max_borrow = pool.available_to_borrow(alice, usdc.address)
    assert max_borrow == 1_500 * USDC
    pool.borrow(usdc.address, max_borrow, sender=alice)
    assert pool.available_to_borrow(alice, usdc.address) == 0
    with boa.reverts("insufficient collateral"):
        pool.borrow(usdc.address, 1, sender=alice)


def test_borrow_without_collateral_reverts(pool, usdc, alice, liquidity):
    with boa.reverts("insufficient collateral"):
        pool.borrow(usdc.address, 1, sender=alice)


def test_borrow_more_than_liquidity_reverts(pool, usdc, weth, alice, bob, fund_and_deposit):
    fund_and_deposit(usdc, bob, 100 * USDC)
    fund_and_deposit(weth, alice, 10 * ETH)
    with boa.reverts("insufficient liquidity"):
        pool.borrow(usdc.address, 100 * USDC + 1, sender=alice)


def test_borrow_to_receiver(pool, usdc, weth, alice, bob, liquidity, fund_and_deposit):
    fund_and_deposit(weth, alice, 1 * ETH)
    pool.borrow(usdc.address, 100 * USDC, bob, sender=alice)
    assert usdc.balanceOf(bob) == 100 * USDC
    assert pool.debt_balance(alice, usdc.address) == 100 * USDC
    assert pool.debt_balance(bob, usdc.address) == 0


def test_multi_collateral_mixed_decimals(pool, usdc, weth, wbtc, alice, liquidity, fund_and_deposit):
    fund_and_deposit(weth, alice, 1 * ETH)  # $2,000 * 75% = 1,500
    fund_and_deposit(wbtc, alice, BTC // 10)  # $4,000 * 70% = 2,800
    fund_and_deposit(usdc, alice, 1_000 * USDC)  # $1,000 * 80% = 800
    assert pool.available_to_borrow(alice, usdc.address) == 5_100 * USDC
    # borrow ETH against all of it: 5,100 / 2,000 = 2.55 ETH
    assert pool.available_to_borrow(alice, weth.address) == 255 * ETH // 100
    pool.borrow(weth.address, 255 * ETH // 100, sender=alice)
    with boa.reverts("insufficient collateral"):
        pool.borrow(usdc.address, 1, sender=alice)


def test_cannot_withdraw_collateral_backing_debt(pool, usdc, weth, alice, liquidity, fund_and_deposit):
    fund_and_deposit(weth, alice, 10 * ETH)
    pool.borrow(usdc.address, 7_500 * USDC, sender=alice)  # needs exactly 5 ETH
    with boa.reverts("insufficient collateral"):
        pool.withdraw(weth.address, 5 * ETH + 1, sender=alice)
    pool.withdraw(weth.address, 5 * ETH, sender=alice)
    with boa.reverts("insufficient collateral"):
        pool.withdraw(weth.address, MAX_UINT, sender=alice)


def test_collateral_toggle(pool, usdc, weth, alice, liquidity, fund_and_deposit):
    fund_and_deposit(weth, alice, 1 * ETH)
    pool.set_collateral(weth.address, False, sender=alice)
    assert pool.collateral_disabled(alice, weth.address)
    assert account(pool, alice)["collateral_value"] == 0
    with boa.reverts("insufficient collateral"):
        pool.borrow(usdc.address, 1, sender=alice)

    pool.set_collateral(weth.address, True, sender=alice)
    pool.borrow(usdc.address, 100 * USDC, sender=alice)
    with boa.reverts("insufficient collateral"):
        pool.set_collateral(weth.address, False, sender=alice)


def test_non_collateral_asset(pool, usdc, weth, alice, liquidity, fund_and_deposit):
    pool.set_risk_params(weth.address, 0, 0, 0)
    fund_and_deposit(weth, alice, 10 * ETH)
    assert account(pool, alice)["borrow_power"] == 0
    with boa.reverts("insufficient collateral"):
        pool.borrow(usdc.address, 1, sender=alice)


# --- repay -------------------------------------------------------------------------


def test_partial_repay(pool, usdc, weth, alice, liquidity, fund_and_deposit):
    fund_and_deposit(weth, alice, 10 * ETH)
    pool.borrow(usdc.address, 1_000 * USDC, sender=alice)
    usdc.approve(pool.address, MAX_UINT, sender=alice)
    assert pool.repay(usdc.address, 400 * USDC, sender=alice) == 400 * USDC
    assert pool.debt_balance(alice, usdc.address) == 600 * USDC
    assert market_state(pool, usdc)["total_borrows"] == 600 * USDC


def test_full_repay_with_max(pool, usdc, weth, alice, liquidity, fund_and_deposit):
    fund_and_deposit(weth, alice, 10 * ETH)
    pool.borrow(usdc.address, 1_000 * USDC, sender=alice)
    boa.env.time_travel(seconds=30 * 86400)
    debt = pool.debt_balance(alice, usdc.address)
    assert debt > 1_000 * USDC
    fund(usdc, alice, debt - 1_000 * USDC, pool)  # top up for interest
    assert pool.repay(usdc.address, MAX_UINT, sender=alice) == debt
    assert pool.debt_balance(alice, usdc.address) == 0
    assert usdc.balanceOf(alice) == 0
    # all collateral can now be withdrawn
    pool.withdraw(weth.address, MAX_UINT, sender=alice)
    assert weth.balanceOf(alice) == 10 * ETH


def test_overpay_is_capped(pool, usdc, weth, alice, liquidity, fund_and_deposit):
    fund_and_deposit(weth, alice, 10 * ETH)
    pool.borrow(usdc.address, 1_000 * USDC, sender=alice)
    fund(usdc, alice, 5_000 * USDC, pool)
    assert pool.repay(usdc.address, 5_000 * USDC, sender=alice) == 1_000 * USDC
    assert usdc.balanceOf(alice) == 5_000 * USDC


def test_repay_on_behalf(pool, usdc, weth, alice, bob, liquidity, fund_and_deposit):
    fund_and_deposit(weth, alice, 10 * ETH)
    pool.borrow(usdc.address, 1_000 * USDC, sender=alice)
    fund(usdc, bob, 1_000 * USDC, pool)
    pool.repay(usdc.address, MAX_UINT, alice, sender=bob)
    assert pool.debt_balance(alice, usdc.address) == 0
    assert usdc.balanceOf(bob) == 0
    assert usdc.balanceOf(alice) == 1_000 * USDC


def test_repay_without_debt_reverts(pool, usdc, alice):
    with boa.reverts("no debt"):
        pool.repay(usdc.address, 1, sender=alice)


def test_borrow_twice_accumulates(pool, usdc, weth, alice, liquidity, fund_and_deposit):
    fund_and_deposit(weth, alice, 10 * ETH)
    pool.borrow(usdc.address, 1_000 * USDC, sender=alice)
    boa.env.time_travel(seconds=86400)
    debt_before = pool.debt_balance(alice, usdc.address)
    pool.borrow(usdc.address, 500 * USDC, sender=alice)
    assert pool.debt_balance(alice, usdc.address) == debt_before + 500 * USDC
