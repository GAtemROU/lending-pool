"""
End-to-end walkthrough on a local titanoboa EVM:

    deposit -> borrow -> a year of interest -> price crash -> liquidation

Run:  python scripts/demo.py
"""

import os

import boa

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WAD = 10**18
USDC, ETH = 10**6, 10**18
MAX_UINT = 2**256 - 1


def c(*parts):
    return os.path.join(ROOT, "contracts", *parts)


def usd(wad):
    return f"${wad / WAD:,.2f}"


def hf(pool, user):
    v = pool.health_factor(user)
    return "inf" if v == MAX_UINT else f"{v / WAD:.4f}"


def main():
    erc20 = boa.load_partial(c("mocks", "MockERC20.vy"))
    usdc = erc20.deploy("USD Coin", "USDC", 6)
    weth = erc20.deploy("Wrapped Ether", "WETH", 18)

    oracle = boa.load(c("SimplePriceOracle.vy"), 0)
    oracle.set_price(usdc.address, 1 * WAD)
    oracle.set_price(weth.address, 2_000 * WAD)

    model = boa.load(c("JumpRateModel.vy"), 2 * 10**16, 20 * 10**16, 300 * 10**16, 80 * 10**16)
    pool = boa.load(c("LendingPool.vy"), oracle.address, boa.env.eoa)
    #                                  cf        lt        bonus    reserve factor
    pool.list_market(usdc.address, model.address, 80 * 10**16, 85 * 10**16, 5 * 10**16, 10 * 10**16)
    pool.list_market(weth.address, model.address, 75 * 10**16, 80 * 10**16, 5 * 10**16, 15 * 10**16)

    lender, borrower, liquidator = (boa.env.generate_address(n) for n in ("lender", "borrower", "liq"))
    for user, token, amount in [
        (lender, usdc, 100_000 * USDC),
        (borrower, weth, 10 * ETH),
        (liquidator, usdc, 50_000 * USDC),
    ]:
        token.mint(user, amount)
        token.approve(pool.address, MAX_UINT, sender=user)

    print("1. Lender supplies 100,000 USDC; borrower supplies 10 WETH ($20,000)")
    pool.deposit(usdc.address, 100_000 * USDC, sender=lender)
    pool.deposit(weth.address, 10 * ETH, sender=borrower)
    print(f"   borrower can borrow up to {pool.available_to_borrow(borrower, usdc.address) / USDC:,.2f} USDC")

    print("2. Borrower takes 14,000 USDC")
    pool.borrow(usdc.address, 14_000 * USDC, sender=borrower)
    print(f"   utilization {pool.utilization(usdc.address) / WAD:.2%}, "
          f"borrow APR {pool.borrow_rate_per_second(usdc.address) * 365 * 86400 / WAD:.2%}, "
          f"health factor {hf(pool, borrower)}")

    print("3. One year passes")
    boa.env.time_travel(seconds=365 * 86400)
    debt = pool.debt_balance(borrower, usdc.address)
    print(f"   borrower owes {debt / USDC:,.2f} USDC; "
          f"lender balance {pool.supply_balance(lender, usdc.address) / USDC:,.2f} USDC; "
          f"health factor {hf(pool, borrower)}")

    print("4. ETH drops to $1,700")
    oracle.set_price(weth.address, 1_700 * WAD)
    acct = pool.account_data(borrower)
    print(f"   collateral {usd(acct[0])}, debt {usd(acct[3])}, health factor {hf(pool, borrower)}")

    print("5. Liquidator repays as much as allowed and takes WETH")
    repaid, seized = pool.liquidate(
        borrower, usdc.address, weth.address, MAX_UINT, True, sender=liquidator
    )
    profit = seized * 1_700 * WAD // ETH - repaid * WAD // USDC
    print(f"   repaid {repaid / USDC:,.2f} USDC, seized {seized / ETH:.4f} WETH "
          f"(profit ~{usd(profit)})")
    print(f"   borrower now owes {pool.debt_balance(borrower, usdc.address) / USDC:,.2f} USDC, "
          f"health factor {hf(pool, borrower)}")

    pool.accrue_interest(usdc.address)
    reserves = pool.market(usdc.address)[2]
    print(f"6. Protocol reserves earned: {reserves / USDC:,.2f} USDC")


if __name__ == "__main__":
    main()
