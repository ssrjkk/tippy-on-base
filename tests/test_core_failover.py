"""core.get_transaction / get_transaction_receipt failover semantics.

Check all providers for a missing transaction. A failed lookup on one
provider makes a negative answer inconclusive. Even a unanimous miss
does not prove the transaction cannot appear later.
"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from web3.exceptions import TransactionNotFound

from bot import config
from bot.chain import core, network

TX = {"hash": "0x" + "ab" * 32, "nonce": 0}


def _provider(get_tx=None, get_receipt=None, name="p"):
    eth = SimpleNamespace(
        get_transaction=get_tx or (lambda h: None),
        get_transaction_receipt=get_receipt or (lambda h: None),
    )
    p = SimpleNamespace(eth=eth, provider=SimpleNamespace(endpoint_uri=name))
    return p


@pytest.fixture(autouse=True)
def _isolated_pool(monkeypatch):
    monkeypatch.setattr(core, "w3", Mock(spec=[]))
    monkeypatch.setattr(core, "_w3_providers", [])
    monkeypatch.setattr(core, "_cb_fail_times", [])
    monkeypatch.setattr(core, "_cb_open_until", 0.0)
    yield


def test_withdrawal_code_check_filters_every_provider_by_chain(monkeypatch):
    first, wrong, right = _provider(), _provider(), _provider()
    first.eth.chain_id = right.eth.chain_id = config.EXPECTED_CHAIN_ID
    wrong.eth.chain_id = config.EXPECTED_CHAIN_ID + 1
    first.eth.get_code = Mock(side_effect=ConnectionError("offline"))
    wrong.eth.get_code = Mock(return_value=b"")
    right.eth.get_code = Mock(return_value=b"\x60")
    monkeypatch.setattr(core, "w3", first)
    monkeypatch.setattr(core, "_w3_providers", [wrong])
    with pytest.raises(RuntimeError, match="chain mismatch"):
        network.is_contract_sync(core.HOT_WALLET)
    monkeypatch.setattr(core, "_w3_providers", [wrong, right])
    assert network.is_contract_sync(core.HOT_WALLET) is True
    wrong.eth.get_code.assert_not_called()
    right.eth.get_code.assert_called_once_with(core.HOT_WALLET)


def test_withdrawal_code_check_never_caches_an_inconclusive_or_empty_response(monkeypatch):
    provider = _provider()
    provider.eth.chain_id = config.EXPECTED_CHAIN_ID
    provider.eth.get_code = Mock(side_effect=[ConnectionError("offline"), None, b"", b"\x00"])
    monkeypatch.setattr(core, "w3", provider)
    for message in ("offline", "invalid eth_getCode"):
        with pytest.raises(RuntimeError, match=message):
            network.is_contract_sync(core.HOT_WALLET)
    assert network.is_contract_sync(core.HOT_WALLET) is False
    assert network.is_contract_sync(core.HOT_WALLET) is True
    assert provider.eth.get_code.call_count == 4


def test_get_transaction_any_provider_has_it_wins(monkeypatch):
    """First provider returns None (evicted/out of sync); a later one has it:
    the tx is pending, must be reported — never 'dropped'."""
    p1 = _provider(get_tx=lambda h: None)
    p2 = _provider(get_tx=lambda h: dict(TX))
    monkeypatch.setattr(core, "w3", p1)
    monkeypatch.setattr(core, "_w3_providers", [p2])
    assert core.get_transaction("0x" + "ab" * 32) == dict(TX)
    p1.eth.get_transaction = Mock(side_effect=TransactionNotFound("unknown"))
    assert core.get_transaction(TX["hash"]) == dict(TX)


def test_get_transaction_all_none_is_dropped(monkeypatch):
    p1 = _provider(get_tx=lambda h: None)
    p2 = _provider(get_tx=lambda h: None)
    monkeypatch.setattr(core, "w3", p1)
    monkeypatch.setattr(core, "_w3_providers", [p2])
    assert core.get_transaction("0x" + "ab" * 32) is None
    p1.eth.get_transaction = Mock(side_effect=TransactionNotFound("unknown"))
    p2.eth.get_transaction = Mock(side_effect=TransactionNotFound("unknown"))
    assert core.get_transaction(TX["hash"]) is None
    assert not core._cb_fail_times


def test_get_transaction_error_plus_none_raises(monkeypatch):
    """One provider errors, the other reports None: the conclusion 'dropped'
    is not safe — raise so the refund sweep keeps the row pending."""
    p1 = _provider(get_tx=lambda h: (_ for _ in ()).throw(ConnectionError("down")))
    p2 = _provider(get_tx=lambda h: None)
    monkeypatch.setattr(core, "w3", p1)
    monkeypatch.setattr(core, "_w3_providers", [p2])
    with pytest.raises(RuntimeError):
        core.get_transaction("0x" + "ab" * 32)
    p2.eth.get_transaction = Mock(side_effect=TransactionNotFound("unknown"))
    with pytest.raises(RuntimeError, match="down"):
        core.get_transaction(TX["hash"])


def test_get_transaction_first_missing_second_errors_raises(monkeypatch):
    p1 = _provider(get_tx=lambda h: None)
    p2 = _provider(get_tx=lambda h: (_ for _ in ()).throw(ConnectionError("down")))
    monkeypatch.setattr(core, "w3", p1)
    monkeypatch.setattr(core, "_w3_providers", [p2])
    with pytest.raises(RuntimeError):
        core.get_transaction("0x" + "ab" * 32)


def test_receipt_any_provider_has_it_wins(monkeypatch):
    """A lagging primary missing the block must not hide a mined receipt."""
    rec = {"status": 1, "transactionHash": "0x" + "ab" * 32}
    p1 = _provider(get_receipt=lambda h: None)
    p2 = _provider(get_receipt=lambda h: dict(rec))
    monkeypatch.setattr(core, "w3", p1)
    monkeypatch.setattr(core, "_w3_providers", [p2])
    assert core.get_transaction_receipt("0x" + "ab" * 32) == dict(rec)
    p1.eth.get_transaction_receipt = Mock(side_effect=TransactionNotFound("unknown"))
    assert core.get_transaction_receipt(TX["hash"]) == dict(rec)


def test_receipt_all_none_is_unmined(monkeypatch):
    p1 = _provider(get_receipt=lambda h: None)
    p2 = _provider(get_receipt=lambda h: None)
    monkeypatch.setattr(core, "w3", p1)
    monkeypatch.setattr(core, "_w3_providers", [p2])
    assert core.get_transaction_receipt("0x" + "ab" * 32) is None
    p1.eth.get_transaction_receipt = Mock(side_effect=TransactionNotFound("unknown"))
    p2.eth.get_transaction_receipt = Mock(side_effect=TransactionNotFound("unknown"))
    assert core.get_transaction_receipt(TX["hash"]) is None
    assert not core._cb_fail_times


def test_receipt_error_plus_none_raises(monkeypatch):
    p1 = _provider(get_receipt=lambda h: (_ for _ in ()).throw(ConnectionError("down")))
    p2 = _provider(get_receipt=lambda h: None)
    monkeypatch.setattr(core, "w3", p1)
    monkeypatch.setattr(core, "_w3_providers", [p2])
    with pytest.raises(RuntimeError):
        core.get_transaction_receipt("0x" + "ab" * 32)
    p2.eth.get_transaction_receipt = Mock(side_effect=TransactionNotFound("unknown"))
    with pytest.raises(RuntimeError, match="down"):
        core.get_transaction_receipt(TX["hash"])
