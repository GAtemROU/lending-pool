# Vyper Lending Pool

A multi-asset, over-collateralized money market (Compound/Aave style) written in **Vyper 0.4.3**, with a full **titanoboa + pytest + hypothesis** test suite.

Users supply tokens to earn interest, borrow other tokens against their collateral, and unhealthy positions are liquidated by third parties at a discount.

## Contracts

| File | Purpose |
|---|---|
| `contracts/LendingPool.vy` | Core protocol: supply, withdraw, borrow, repay, liquidate, interest accrual, risk checks, admin |
| `contracts/JumpRateModel.vy` | Utilization-based interest rate curve with a kink |
| `contracts/SimplePriceOracle.vy` | Owner-fed USD price feed with staleness check (stand-in for Chainlink) |
| `contracts/mocks/MockERC20.vy` | Mintable ERC20 with configurable decimals, for tests |

## How it works

### Supplying
`deposit(asset, amount)` transfers tokens in and mints **shares**. As borrowers pay interest, each share is worth more underlying (`exchange_rate`). `withdraw(asset, amount)` burns shares; pass `max_value(uint256)` to withdraw everything.

The pool tracks its own `cash` per market instead of reading `balanceOf`, so tokens sent directly to the pool cannot manipulate the share price (first-depositor inflation attack).

### Borrowing
Each market has risk parameters:

| Parameter | Meaning | Example (WETH) |
|---|---|---|
| `collateral_factor` | Max you can borrow against $1 of this collateral | 75% |
| `liquidation_threshold` | Debt/collateral ratio where liquidation starts | 80% |
| `liquidation_bonus` | Discount a liquidator gets on seized collateral | 5% |
| `reserve_factor` | Share of interest kept by the protocol | 15% |

`borrow`, `withdraw` and `set_collateral(asset, False)` all require `debt_value <= Σ collateral_value × collateral_factor` afterwards. `available_to_borrow(user, asset)` returns the exact amount that can still be borrowed.

Supplied assets count as collateral by default; `set_collateral(asset, False)` opts an asset out (it can then never be seized).

### Interest
Debt is stored as `(principal, borrow_index_at_last_touch)`; the market's `borrow_index` grows every second:

```
factor        = borrow_rate_per_second × seconds_elapsed
total_borrows += total_borrows × factor
reserves      += interest × reserve_factor
borrow_index  += borrow_index × factor
user_debt     = principal × borrow_index / user_index      (rounded up)
```

The borrow rate comes from `JumpRateModel`:

```
utilization = borrows / (cash + borrows − reserves)
rate = base + U × slope                         if U ≤ kink
rate = base + kink × slope + (U − kink) × jump  if U > kink
```

### Health factor & liquidation
```
health_factor = Σ(collateral_value × liquidation_threshold) / Σ(debt_value)
```
When `health_factor < 1`, anyone can call
`liquidate(borrower, debt_asset, collateral_asset, repay_amount, receive_underlying)`:

* up to **50%** of the debt can be repaid per call (close factor), or **100%** if `health_factor < 0.95`;
* the liquidator receives collateral worth `repaid × (1 + liquidation_bonus)`, as pool shares (default, always possible) or as tokens;
* if the collateral is not enough, all of it is seized and the repayment shrinks to match. The rest stays as bad debt.

### Admin & safety
* Two-step ownership (`transfer_ownership` → `accept_ownership`).
* A **guardian** (or owner) can `pause()`; only the owner can `unpause()`. Pausing stops deposit/withdraw/borrow; **repay and liquidate keep working** so the pool can stay solvent.
* Per-market supply/borrow caps, borrowing on/off switch, risk parameter updates (validated so that `liquidation_threshold × (1 + bonus) ≤ 100%`), reserve withdrawal.
* `@nonreentrant` on every state-changing user function; state is updated before any token transfer; transfers work with tokens that return no value (USDT-style).
* Rounding always favours the protocol: debt rounds up, minted shares round down, burned shares round up.
* Borrow rate is capped at ~1000% APR so a broken rate model cannot overflow accrual.

## Quick start

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# compile
.venv/bin/vyper contracts/LendingPool.vy

# run all tests (~25 s)
.venv/bin/pytest

# deeper fuzzing campaign
FUZZ_EXAMPLES=500 .venv/bin/pytest tests/test_invariants.py

# end-to-end walkthrough
.venv/bin/python scripts/demo.py
```

Demo output:

```
1. Lender supplies 100,000 USDC; borrower supplies 10 WETH ($20,000)
   borrower can borrow up to 15,000.00 USDC
2. Borrower takes 14,000 USDC
   utilization 14.00%, borrow APR 4.80%, health factor 1.1429
3. One year passes
   borrower owes 14,672.00 USDC; lender balance 100,604.80 USDC; health factor 1.0905
4. ETH drops to $1,700
   collateral $17,000.00, debt $14,672.00, health factor 0.9269
5. Liquidator repays as much as allowed and takes WETH
   repaid 14,672.00 USDC, seized 9.0621 WETH (profit ~$733.60)
   borrower now owes 0.00 USDC, health factor inf
6. Protocol reserves earned: 67.20 USDC
```

## Tests

| File | Covers |
|---|---|
| `test_rate_model.py` | Utilization, kinked borrow rate, supply rate |
| `test_admin.py` | Listing, risk param validation, caps, pause/guardian, ownership |
| `test_supply.py` | Deposits, withdrawals, share math, donation-attack resistance |
| `test_borrow.py` | Collateral checks, mixed decimals, collateral toggle, repay |
| `test_interest.py` | Exact interest/index/reserve math, compounding, reserve withdrawal |
| `test_liquidation.py` | Close factor, full liquidation, insufficient collateral, same-asset, stale oracle |
| `test_invariants.py` | Hypothesis stateful fuzzing of random action sequences |

Invariants fuzzed after every step:
1. Pool's token balance equals its internal `cash` for each market.
2. `cash + total_borrows ≥ total_reserves`.
3. Sum of all suppliers' balances ≤ what the pool owes suppliers.
4. Sum of individual debts equals `total_borrows` (up to rounding).
5. Any successful borrow/withdraw leaves the user within their borrow power; a borrow within `available_to_borrow` always succeeds; a repay never lowers the health factor.

## Known limitations

These are deliberate simplifications. Address them before any real deployment, and get an audit:

* **Oracle** is a trusted, owner-fed mock. Production needs a decentralized feed adapter (e.g. Chainlink with sequencer and deviation checks).
* **Bad debt** stays on the books; it is not socialized or covered by reserves.
* **Fee-on-transfer and rebasing tokens** are not supported.
* Pool shares are not transferable ERC20 tokens.
* If a market's rate model starts reverting, `set_rate_model` cannot replace it, because it settles interest with the old model first.
* Up to 16 markets; each health check iterates over all of them.
