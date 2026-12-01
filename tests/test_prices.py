from types import SimpleNamespace

import pytest

from app.demo_trader import _normalise_price
from app.mt5_client import MT5Error


def test_price_normalization_uses_trade_tick_size():
    info = SimpleNamespace(digits=2, point=0.01, trade_tick_size=0.05)

    assert _normalise_price(3000.03, info, "down") == 3000.00
    assert _normalise_price(3000.03, info, "up") == 3000.05
    assert _normalise_price(3000.03, info) == 3000.05


def test_price_normalization_rejects_invalid_tick_size():
    info = SimpleNamespace(digits=2, point=0.01, trade_tick_size=0.0)

    with pytest.raises(MT5Error, match="Invalid broker trade tick size"):
        _normalise_price(3000.0, info)
