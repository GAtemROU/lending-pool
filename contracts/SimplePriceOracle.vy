# pragma version ~=0.4.3
"""
@title Simple Price Oracle
@license MIT
@notice Owner-fed USD price feed. Prices are USD per ONE WHOLE token,
        scaled by 1e18 (e.g. 2000e18 for an ETH-like asset), regardless
        of the token's own decimals.
@dev Intended for tests and local deployments. In production this would
     be replaced by an adapter over a decentralized feed (e.g. Chainlink)
     that exposes the same `get_price` interface.
"""

struct PriceData:
    price: uint256
    updated_at: uint256


event PriceUpdated:
    asset: indexed(address)
    price: uint256
    updated_at: uint256


event OwnershipTransferred:
    previous_owner: indexed(address)
    new_owner: indexed(address)


owner: public(address)
max_age: public(uint256)
prices: public(HashMap[address, PriceData])


@deploy
def __init__(_max_age: uint256):
    """
    @param _max_age Seconds after which a price is considered stale (0 = never)
    """
    self.owner = msg.sender
    self.max_age = _max_age


@external
def set_price(asset: address, price: uint256):
    assert msg.sender == self.owner, "not owner"
    assert price > 0, "zero price"
    self.prices[asset] = PriceData(price=price, updated_at=block.timestamp)
    log PriceUpdated(asset=asset, price=price, updated_at=block.timestamp)


@external
def set_max_age(_max_age: uint256):
    assert msg.sender == self.owner, "not owner"
    self.max_age = _max_age


@external
def transfer_ownership(new_owner: address):
    assert msg.sender == self.owner, "not owner"
    assert new_owner != empty(address), "zero address"
    log OwnershipTransferred(previous_owner=self.owner, new_owner=new_owner)
    self.owner = new_owner


@external
@view
def get_price(asset: address) -> uint256:
    """
    @notice USD price of one whole `asset` token, scaled by 1e18.
    @dev Reverts if the price was never set or is stale.
    """
    data: PriceData = self.prices[asset]
    assert data.price > 0, "price not set"
    if self.max_age > 0:
        assert block.timestamp - data.updated_at <= self.max_age, "stale price"
    return data.price
