import boa

from conftest import MAX_UINT, WAD, fund, market_state


def test_first_deposit_mints_shares_one_to_one(pool, usdc, alice):
    fund(usdc, alice, 1_000 * 10**6, pool)
    pool.deposit(usdc.address, 1_000 * 10**6, sender=alice)
    assert pool.shares_of(alice, usdc.address) == 1_000 * 10**6
    assert pool.supply_balance(alice, usdc.address) == 1_000 * 10**6
    assert usdc.balanceOf(pool.address) == 1_000 * 10**6
    assert usdc.balanceOf(alice) == 0
    s = market_state(pool, usdc)
    assert s["cash"] == 1_000 * 10**6
    assert s["total_shares"] == 1_000 * 10**6
    assert pool.exchange_rate(usdc.address) == WAD


def test_deposit_emits_event(pool, usdc, alice):
    fund(usdc, alice, 500, pool)
    pool.deposit(usdc.address, 500, sender=alice)
    logs = pool.get_logs()
    deposit = [e for e in logs if type(e).__name__ == "Deposit"][0]
    assert deposit.sender == alice
    assert deposit.on_behalf_of == alice
    assert deposit.amount == 500
    assert deposit.shares == 500


def test_deposit_on_behalf(pool, usdc, alice, bob):
    fund(usdc, alice, 100, pool)
    pool.deposit(usdc.address, 100, bob, sender=alice)
    assert pool.shares_of(bob, usdc.address) == 100
    assert pool.shares_of(alice, usdc.address) == 0


def test_deposit_zero_reverts(pool, usdc, alice):
    with boa.reverts("zero amount"):
        pool.deposit(usdc.address, 0, sender=alice)


def test_deposit_to_zero_address_reverts(pool, usdc, alice):
    fund(usdc, alice, 100, pool)
    with boa.reverts("zero address"):
        pool.deposit(usdc.address, 100, "0x" + "00" * 20, sender=alice)


def test_deposit_without_allowance_reverts(pool, usdc, alice):
    usdc.mint(alice, 100)
    with boa.reverts():
        pool.deposit(usdc.address, 100, sender=alice)


def test_partial_withdraw(pool, usdc, alice):
    fund(usdc, alice, 1_000, pool)
    pool.deposit(usdc.address, 1_000, sender=alice)
    assert pool.withdraw(usdc.address, 400, sender=alice) == 400
    assert usdc.balanceOf(alice) == 400
    assert pool.supply_balance(alice, usdc.address) == 600


def test_withdraw_all_with_max(pool, usdc, alice):
    fund(usdc, alice, 1_000, pool)
    pool.deposit(usdc.address, 1_000, sender=alice)
    pool.withdraw(usdc.address, MAX_UINT, sender=alice)
    assert usdc.balanceOf(alice) == 1_000
    assert pool.shares_of(alice, usdc.address) == 0
    assert market_state(pool, usdc)["total_shares"] == 0


def test_withdraw_to_receiver(pool, usdc, alice, bob):
    fund(usdc, alice, 1_000, pool)
    pool.deposit(usdc.address, 1_000, sender=alice)
    pool.withdraw(usdc.address, 1_000, bob, sender=alice)
    assert usdc.balanceOf(bob) == 1_000


def test_withdraw_more_than_balance_reverts(pool, usdc, alice, bob):
    fund(usdc, alice, 1_000, pool)
    fund(usdc, bob, 1_000, pool)
    pool.deposit(usdc.address, 1_000, sender=alice)
    pool.deposit(usdc.address, 1_000, sender=bob)
    with boa.reverts("insufficient balance"):
        pool.withdraw(usdc.address, 1_001, sender=alice)


def test_withdraw_with_no_position_reverts(pool, usdc, alice):
    with boa.reverts():
        pool.withdraw(usdc.address, MAX_UINT, sender=alice)


def test_donation_does_not_change_exchange_rate(pool, usdc, alice, bob):
    """Tokens sent straight to the pool are ignored (internal cash accounting),
    which defeats the classic first-depositor share inflation attack."""
    fund(usdc, alice, 1, pool)
    pool.deposit(usdc.address, 1, sender=alice)
    usdc.mint(alice, 1_000_000 * 10**6)
    usdc.transfer(pool.address, 1_000_000 * 10**6, sender=alice)  # donation
    assert pool.exchange_rate(usdc.address) == WAD

    fund(usdc, bob, 1_000 * 10**6, pool)
    pool.deposit(usdc.address, 1_000 * 10**6, sender=bob)
    assert pool.shares_of(bob, usdc.address) == 1_000 * 10**6
    assert pool.supply_balance(bob, usdc.address) == 1_000 * 10**6


def test_two_suppliers_share_pro_rata(pool, usdc, alice, bob):
    fund(usdc, alice, 3_000, pool)
    fund(usdc, bob, 1_000, pool)
    pool.deposit(usdc.address, 3_000, sender=alice)
    pool.deposit(usdc.address, 1_000, sender=bob)
    assert pool.shares_of(alice, usdc.address) == 3 * pool.shares_of(bob, usdc.address)
