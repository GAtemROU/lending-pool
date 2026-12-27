import boa
import pytest

from conftest import RATE_PARAMS, WAD, YEAR, path

P = RATE_PARAMS
BASE = P["base"] // YEAR
MULT = P["multiplier"] // YEAR
JUMP = P["jump"] // YEAR
KINK = P["kink"]


def expected_rate(util):
    if util <= KINK:
        return BASE + util * MULT // WAD
    return BASE + KINK * MULT // WAD + (util - KINK) * JUMP // WAD


def test_params(rate_model):
    assert rate_model.base_rate_per_second() == BASE
    assert rate_model.multiplier_per_second() == MULT
    assert rate_model.jump_multiplier_per_second() == JUMP
    assert rate_model.kink() == KINK


def test_kink_above_100_percent_rejected():
    with boa.reverts("kink > 100%"):
        boa.load(path("JumpRateModel.vy"), 0, 0, 0, WAD + 1)


@pytest.mark.parametrize(
    "cash,borrows,reserves,expected",
    [
        (100, 0, 0, 0),  # nothing borrowed
        (0, 0, 0, 0),  # empty market
        (50, 50, 0, WAD // 2),
        (60, 50, 10, WAD // 2),  # reserves are excluded from the denominator
        (0, 100, 0, WAD),  # fully utilized
        (0, 100, 200, WAD),  # pathological: reserves exceed assets -> capped
    ],
)
def test_utilization(rate_model, cash, borrows, reserves, expected):
    assert rate_model.utilization(cash, borrows, reserves) == expected


@pytest.mark.parametrize("util_pct", [0, 10, 50, 80, 81, 90, 100])
def test_borrow_rate_curve(rate_model, util_pct):
    borrows = util_pct
    cash = 100 - util_pct
    util = rate_model.utilization(cash, borrows, 0)
    assert rate_model.borrow_rate(cash, borrows, 0) == expected_rate(util)


def test_jump_is_steeper_than_normal_slope(rate_model):
    # +10% utilization below the kink vs. +10% above it
    below = rate_model.borrow_rate(30, 70, 0) - rate_model.borrow_rate(40, 60, 0)
    above = rate_model.borrow_rate(0, 100, 0) - rate_model.borrow_rate(10, 90, 0)
    assert above > 10 * below


def test_supply_rate(rate_model):
    cash, borrows, rf = 40, 60, 10 * 10**16
    util = rate_model.utilization(cash, borrows, 0)
    borrow_rate = rate_model.borrow_rate(cash, borrows, 0)
    expected = (borrow_rate * (WAD - rf) // WAD) * util // WAD
    assert rate_model.supply_rate(cash, borrows, 0, rf) == expected
    assert rate_model.supply_rate(cash, borrows, 0, rf) < borrow_rate
