import boa

from conftest import MAX_UINT, RISK, WAD, YEAR, fund, market_state

ETH = 10**18
USDC = 10**6


def setup_half_utilized(pool, usdc, weth, alice, bob, fund_and_deposit):
    """Bob supplies 100k USDC, Alice borrows 50k against 100 ETH -> 50% utilization."""
    fund_and_deposit(usdc, bob, 100_000 * USDC)
    fund_and_deposit(weth, alice, 100 * ETH)
    pool.borrow(usdc.address, 50_000 * USDC, sender=alice)


def ceil_div(a, b):
    return -(-a // b)


def test_interest_accrues_exactly(pool, usdc, weth, rate_model, alice, bob, fund_and_deposit):
    setup_half_utilized(pool, usdc, weth, alice, bob, fund_and_deposit)
    s0 = market_state(pool, usdc)
    rate = rate_model.borrow_rate(s0["cash"], s0["total_borrows"], s0["total_reserves"])
    assert pool.borrow_rate_per_second(usdc.address) == rate
    assert pool.utilization(usdc.address) == WAD // 2

    boa.env.time_travel(seconds=YEAR)

    factor = rate * YEAR
    interest = s0["total_borrows"] * factor // WAD
    index = WAD + WAD * factor // WAD
    rf = RISK["usdc"][3]

    s1 = market_state(pool, usdc)
    assert s1["total_borrows"] == s0["total_borrows"] + interest
    assert s1["total_reserves"] == interest * rf // WAD
    assert s1["borrow_index"] == index
    assert pool.debt_balance(alice, usdc.address) == ceil_div(50_000 * USDC * index, WAD)

    # 2% base + 50% * 20% slope = 12% APR (minus per-second truncation)
    apr = interest * 10_000 // (50_000 * USDC)
    assert apr in (1199, 1200)

    # Suppliers earn the interest minus the reserve cut.
    assert pool.supply_balance(bob, usdc.address) == 100_000 * USDC + interest - interest * rf // WAD


def test_accrual_persists_and_emits(pool, usdc, weth, alice, bob, fund_and_deposit):
    setup_half_utilized(pool, usdc, weth, alice, bob, fund_and_deposit)
    boa.env.time_travel(seconds=86400)
    expected = market_state(pool, usdc)
    pool.accrue_interest(usdc.address)
    logs = [e for e in pool.get_logs() if type(e).__name__ == "InterestAccrued"]
    assert len(logs) == 1
    assert logs[0].total_borrows == expected["total_borrows"]
    assert market_state(pool, usdc) == expected


def test_accrual_compounds(pool, usdc, weth, alice, bob, fund_and_deposit):
    setup_half_utilized(pool, usdc, weth, alice, bob, fund_and_deposit)
    with boa.env.anchor():
        boa.env.time_travel(seconds=YEAR)
        once = pool.debt_balance(alice, usdc.address)
    for _ in range(12):
        boa.env.time_travel(seconds=YEAR // 12)
        pool.accrue_interest(usdc.address)
    assert pool.debt_balance(alice, usdc.address) > once


def test_no_interest_without_borrows(pool, usdc, bob, fund_and_deposit):
    fund_and_deposit(usdc, bob, 1_000 * USDC)
    boa.env.time_travel(seconds=YEAR)
    assert pool.supply_balance(bob, usdc.address) == 1_000 * USDC
    assert pool.exchange_rate(usdc.address) == WAD


def test_supplier_can_withdraw_principal_plus_interest(
    pool, usdc, weth, alice, bob, fund_and_deposit
):
    setup_half_utilized(pool, usdc, weth, alice, bob, fund_and_deposit)
    boa.env.time_travel(seconds=YEAR)
    fund(usdc, alice, 10_000 * USDC, pool)
    pool.repay(usdc.address, MAX_UINT, sender=alice)

    owed = pool.supply_balance(bob, usdc.address)
    pool.withdraw(usdc.address, MAX_UINT, sender=bob)
    assert usdc.balanceOf(bob) == owed > 100_000 * USDC

    # What is left belongs to the protocol (reserves) plus rounding dust.
    s = market_state(pool, usdc)
    assert s["total_shares"] == 0
    assert s["total_borrows"] == 0
    assert s["cash"] >= s["total_reserves"]
    assert s["cash"] - s["total_reserves"] <= 1


def test_withdraw_reserves(pool, usdc, weth, alice, bob, carol, fund_and_deposit):
    setup_half_utilized(pool, usdc, weth, alice, bob, fund_and_deposit)
    boa.env.time_travel(seconds=YEAR)
    pool.accrue_interest(usdc.address)
    reserves = market_state(pool, usdc)["total_reserves"]
    assert reserves > 0

    with boa.reverts("not owner"):
        pool.withdraw_reserves(usdc.address, reserves, carol, sender=alice)
    with boa.reverts("exceeds reserves"):
        pool.withdraw_reserves(usdc.address, reserves + 1, carol)

    rate_before = pool.exchange_rate(usdc.address)
    pool.withdraw_reserves(usdc.address, reserves, carol)
    assert usdc.balanceOf(carol) == reserves
    assert market_state(pool, usdc)["total_reserves"] == 0
    assert pool.exchange_rate(usdc.address) == rate_before  # suppliers unaffected


def test_high_utilization_hits_jump_rate(pool, usdc, weth, alice, bob, fund_and_deposit):
    fund_and_deposit(usdc, bob, 100_000 * USDC)
    fund_and_deposit(weth, alice, 100 * ETH)
    pool.borrow(usdc.address, 50_000 * USDC, sender=alice)
    rate_50 = pool.borrow_rate_per_second(usdc.address)
    pool.borrow(usdc.address, 45_000 * USDC, sender=alice)  # 95% utilization
    rate_95 = pool.borrow_rate_per_second(usdc.address)
    # 2% + 0.8*20% + 0.15*300% = 63% APR vs 12% APR
    assert rate_95 > 5 * rate_50
    assert pool.supply_rate_per_second(usdc.address) < rate_95


def test_reserve_factor_change_settles_old_interest(pool, usdc, weth, alice, bob, fund_and_deposit):
    setup_half_utilized(pool, usdc, weth, alice, bob, fund_and_deposit)
    boa.env.time_travel(seconds=YEAR)
    expected_reserves = market_state(pool, usdc)["total_reserves"]
    pool.set_reserve_factor(usdc.address, WAD // 2)
    assert market_state(pool, usdc)["total_reserves"] == expected_reserves
