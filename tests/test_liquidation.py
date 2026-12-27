import boa
import pytest

from conftest import MAX_UINT, RISK, WAD, YEAR, account, fund, market_state

ETH = 10**18
USDC = 10**6
WETH_BONUS = RISK["weth"][2]


def ceil_div(a, b):
    return -(-a // b)


@pytest.fixture
def position(pool, usdc, weth, alice, liquidity, fund_and_deposit):
    """Alice: 10 ETH collateral ($20k), max borrow of 15,000 USDC. HF ~= 1.067."""
    fund_and_deposit(weth, alice, 10 * ETH)
    pool.borrow(usdc.address, 15_000 * USDC, sender=alice)
    assert account(pool, alice)["health_factor"] > WAD


@pytest.fixture
def armed_liquidator(pool, usdc, liquidator):
    fund(usdc, liquidator, 100_000 * USDC, pool)
    return liquidator


def set_eth_price(oracle, weth, usd):
    oracle.set_price(weth.address, usd * WAD)


def expected_seize(repay_usdc, eth_price_usd):
    repay_value = repay_usdc * WAD // USDC
    seize_value = repay_value * (WAD + WETH_BONUS) // WAD
    return seize_value * ETH // (eth_price_usd * WAD)


def test_healthy_position_cannot_be_liquidated(pool, usdc, weth, alice, position, armed_liquidator):
    with boa.reverts("healthy position"):
        pool.liquidate(alice, usdc.address, weth.address, 1_000 * USDC, sender=armed_liquidator)


def test_self_liquidation_reverts(pool, usdc, weth, alice, oracle, position):
    set_eth_price(oracle, weth, 1_800)
    with boa.reverts("self liquidation"):
        pool.liquidate(alice, usdc.address, weth.address, 1_000 * USDC, sender=alice)


def test_partial_liquidation_close_factor(pool, usdc, weth, alice, oracle, position, armed_liquidator):
    set_eth_price(oracle, weth, 1_800)  # HF = 18,000 * 0.8 / 15,000 = 0.96
    hf = account(pool, alice)["health_factor"]
    assert 95 * 10**16 <= hf < WAD

    # Ask for everything; only 50% (close factor) may be repaid.
    repaid, seized = pool.liquidate(
        alice, usdc.address, weth.address, MAX_UINT, sender=armed_liquidator
    )
    assert repaid == 7_500 * USDC
    assert seized == expected_seize(7_500 * USDC, 1_800)  # 4.375 ETH
    assert seized == 4_375 * ETH // 1_000

    assert pool.debt_balance(alice, usdc.address) == 7_500 * USDC
    assert pool.supply_balance(alice, weth.address) == 10 * ETH - seized
    # Liquidator received pool shares by default, and can redeem them.
    assert pool.supply_balance(armed_liquidator, weth.address) == seized
    pool.withdraw(weth.address, MAX_UINT, sender=armed_liquidator)
    assert weth.balanceOf(armed_liquidator) == seized
    assert usdc.balanceOf(armed_liquidator) == 92_500 * USDC

    # Liquidation improved the position.
    assert account(pool, alice)["health_factor"] > hf


def test_liquidation_event(pool, usdc, weth, alice, oracle, position, armed_liquidator):
    set_eth_price(oracle, weth, 1_800)
    pool.liquidate(alice, usdc.address, weth.address, 1_000 * USDC, sender=armed_liquidator)
    ev = [e for e in pool.get_logs() if type(e).__name__ == "Liquidation"][0]
    assert ev.liquidator == armed_liquidator
    assert ev.borrower == alice
    assert ev.repaid == 1_000 * USDC
    assert ev.seized_amount == expected_seize(1_000 * USDC, 1_800)
    assert not ev.received_underlying


def test_receive_underlying(pool, usdc, weth, alice, oracle, position, armed_liquidator):
    set_eth_price(oracle, weth, 1_800)
    weth_cash = market_state(pool, weth)["cash"]
    _, seized = pool.liquidate(
        alice, usdc.address, weth.address, 2_000 * USDC, True, sender=armed_liquidator
    )
    assert weth.balanceOf(armed_liquidator) == seized
    assert pool.shares_of(armed_liquidator, weth.address) == 0
    assert market_state(pool, weth)["cash"] == weth_cash - seized


def test_full_liquidation_below_095(pool, usdc, weth, alice, oracle, position, armed_liquidator):
    set_eth_price(oracle, weth, 1_700)  # HF = 13,600 / 15,000 ~= 0.907
    assert account(pool, alice)["health_factor"] < 95 * 10**16
    repaid, seized = pool.liquidate(
        alice, usdc.address, weth.address, MAX_UINT, sender=armed_liquidator
    )
    assert repaid == 15_000 * USDC
    assert seized == expected_seize(15_000 * USDC, 1_700)
    assert pool.debt_balance(alice, usdc.address) == 0
    # Alice keeps the collateral that was not needed.
    assert pool.supply_balance(alice, weth.address) == 10 * ETH - seized


def test_insufficient_collateral_seizes_everything(
    pool, usdc, weth, alice, oracle, position, armed_liquidator
):
    set_eth_price(oracle, weth, 1_000)  # collateral $10k < debt $15k
    repaid, seized = pool.liquidate(
        alice, usdc.address, weth.address, MAX_UINT, sender=armed_liquidator
    )
    assert seized == 10 * ETH
    coll_value = 10 * 1_000 * WAD
    assert repaid == ceil_div(coll_value * WAD // (WAD + WETH_BONUS) * USDC, WAD)
    assert pool.shares_of(alice, weth.address) == 0
    # The uncovered remainder is bad debt left on the books.
    assert pool.debt_balance(alice, usdc.address) == 15_000 * USDC - repaid
    assert account(pool, alice)["collateral_value"] == 0


def test_liquidation_works_while_paused(pool, usdc, weth, alice, oracle, position, armed_liquidator):
    pool.pause()
    set_eth_price(oracle, weth, 1_800)
    pool.liquidate(alice, usdc.address, weth.address, 1_000 * USDC, sender=armed_liquidator)


def test_disabled_collateral_cannot_be_seized(
    pool, usdc, weth, wbtc, alice, oracle, liquidity, fund_and_deposit, armed_liquidator
):
    fund_and_deposit(weth, alice, 10 * ETH)
    fund_and_deposit(wbtc, alice, 10**8)  # $40k, disabled as collateral
    pool.set_collateral(wbtc.address, False, sender=alice)
    pool.borrow(usdc.address, 15_000 * USDC, sender=alice)
    set_eth_price(oracle, weth, 1_800)
    with boa.reverts("not collateral"):
        pool.liquidate(alice, usdc.address, wbtc.address, 1_000 * USDC, sender=armed_liquidator)


def test_liquidation_by_interest_same_asset(pool, usdc, alice, carol, fund_and_deposit, armed_liquidator):
    """A USDC/USDC position becomes unhealthy purely through accrued interest;
    debt and collateral live in the same market."""
    fund_and_deposit(usdc, carol, 2_000 * USDC)
    fund_and_deposit(usdc, alice, 10_000 * USDC)
    pool.borrow(usdc.address, 8_000 * USDC, sender=alice)  # max LTV, 2/3 utilization
    assert account(pool, alice)["health_factor"] > WAD

    # Debt grows at the borrow rate, collateral only at the lower supply rate.
    boa.env.time_travel(seconds=2 * YEAR)
    assert account(pool, alice)["health_factor"] < WAD

    pool.liquidate(alice, usdc.address, usdc.address, 1_000 * USDC, True, sender=armed_liquidator)
    s = market_state(pool, usdc)
    assert usdc.balanceOf(pool.address) == s["cash"]
    assert s["cash"] + s["total_borrows"] >= s["total_reserves"]


def test_stale_price_blocks_risky_actions(pool, usdc, weth, alice, oracle, position):
    oracle.set_max_age(3600)
    boa.env.time_travel(seconds=7200)
    with boa.reverts("stale price"):
        pool.borrow(usdc.address, 1, sender=alice)
    # Repaying never needs a price.
    usdc.approve(pool.address, MAX_UINT, sender=alice)
    pool.repay(usdc.address, 1_000 * USDC, sender=alice)
