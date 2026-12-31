"""Tests for reconcile_stale_x402 — the EIP-3009 reservation sweep."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.fixture()
def _receive(monkeypatch):
    """Ensure _x402_receive_address returns a valid address."""
    from web import x402
    monkeypatch.setattr(
        x402, "_x402_receive_address", lambda: "0x" + "aa" * 20
    )


def _row(tx_hash, payer="0x" + "bb" * 20, tg=777, pay_to="0x" + "aa" * 20, amount_micro=4_000_000):
    return {
        "tx_hash": tx_hash,
        "sender": payer,
        "recipient_tg": str(tg),
        "pay_to": pay_to,
        "amount_micro": amount_micro,
    }


@pytest.mark.usefixtures("_receive")
@pytest.mark.asyncio
async def test_finalize_after_nonce_burned():
    """Nonce burned on-chain + settlement found → finalize_x402_credit called."""
    nonce_hex = "ab" * 32
    tx_key = f"auth:{nonce_hex}"
    settlement_tx = "0x" + "cc" * 32

    with patch("web.x402.ledger") as mock_ledger, \
         patch("web.x402.x402_spec") as mock_spec:
        mock_ledger.x402_auth_reservations = AsyncMock(
            return_value=[_row(tx_key)]
        )
        mock_ledger.x402_invoice_by_addr = AsyncMock(return_value=None)
        mock_ledger.finalize_x402_credit = AsyncMock(return_value=True)
        mock_ledger.release_x402_auth = AsyncMock()

        mock_spec.authorization_burned = MagicMock(return_value=True)
        mock_spec.find_settlement_by_nonce = MagicMock(
            return_value={"tx": settlement_tx, "value": 5_000_000}
        )

        from web.x402 import reconcile_stale_x402
        result = await reconcile_stale_x402()

        assert result == 1
        # The on-chain settlement settled 5 USDC but the QUOTE was 4: the
        # credit must be capped at the quote (excess stays in the receive pool).
        mock_ledger.finalize_x402_credit.assert_awaited_once_with(
            tx_key, settlement_tx, 777, 4_000_000, "0x" + "bb" * 20,
            "0x" + "aa" * 20,
        )
        mock_ledger.release_x402_auth.assert_not_awaited()


@pytest.mark.usefixtures("_receive")
@pytest.mark.asyncio
async def test_release_unburned_nonce():
    """Nonce NOT burned → release_x402_auth called, no finalize."""
    nonce_hex = "ab" * 32
    tx_key = f"auth:{nonce_hex}"

    with patch("web.x402.ledger") as mock_ledger, \
         patch("web.x402.x402_spec") as mock_spec:
        mock_ledger.x402_auth_reservations = AsyncMock(
            return_value=[_row(tx_key)]
        )
        mock_ledger.release_x402_auth = AsyncMock()
        mock_ledger.finalize_x402_credit = AsyncMock()

        mock_spec.authorization_burned = MagicMock(return_value=False)
        mock_spec.find_settlement_by_nonce = MagicMock()

        from web.x402 import reconcile_stale_x402
        result = await reconcile_stale_x402()

        assert result == 0
        mock_ledger.release_x402_auth.assert_awaited_once_with(tx_key)
        mock_ledger.finalize_x402_credit.assert_not_awaited()
        mock_spec.find_settlement_by_nonce.assert_not_called()


@pytest.mark.usefixtures("_receive")
@pytest.mark.asyncio
async def test_retry_on_rpc_failure():
    """authorization_burned returns None (RPC down) → row kept for next sweep."""
    nonce_hex = "ab" * 32
    tx_key = f"auth:{nonce_hex}"

    with patch("web.x402.ledger") as mock_ledger, \
         patch("web.x402.x402_spec") as mock_spec:
        mock_ledger.x402_auth_reservations = AsyncMock(
            return_value=[_row(tx_key)]
        )
        mock_ledger.release_x402_auth = AsyncMock()
        mock_ledger.finalize_x402_credit = AsyncMock()

        mock_spec.authorization_burned = MagicMock(return_value=None)
        mock_spec.find_settlement_by_nonce = MagicMock()

        from web.x402 import reconcile_stale_x402
        result = await reconcile_stale_x402()

        assert result == 0
        mock_ledger.release_x402_auth.assert_not_awaited()
        mock_ledger.finalize_x402_credit.assert_not_awaited()
        mock_spec.find_settlement_by_nonce.assert_not_called()


@pytest.mark.usefixtures("_receive")
@pytest.mark.asyncio
async def test_malformed_nonce_released():
    """Bad nonce format (not valid hex after 'auth:') → release called."""
    tx_key = "auth:not_hex!!"

    with patch("web.x402.ledger") as mock_ledger, \
         patch("web.x402.x402_spec") as mock_spec:
        mock_ledger.x402_auth_reservations = AsyncMock(
            return_value=[_row(tx_key)]
        )
        mock_ledger.release_x402_auth = AsyncMock()
        mock_ledger.finalize_x402_credit = AsyncMock()

        mock_spec.authorization_burned = MagicMock()
        mock_spec.find_settlement_by_nonce = MagicMock()

        from web.x402 import reconcile_stale_x402
        result = await reconcile_stale_x402()

        assert result == 0
        mock_ledger.release_x402_auth.assert_awaited_once_with(tx_key)
        mock_ledger.finalize_x402_credit.assert_not_awaited()
        mock_spec.authorization_burned.assert_not_called()


@pytest.mark.usefixtures("_receive")
@pytest.mark.asyncio
async def test_already_settled_noop():
    """finalize_x402_credit returns False (already settled) → no double-credit."""
    nonce_hex = "ab" * 32
    tx_key = f"auth:{nonce_hex}"
    settlement_tx = "0x" + "cc" * 32

    with patch("web.x402.ledger") as mock_ledger, \
         patch("web.x402.x402_spec") as mock_spec:
        mock_ledger.x402_auth_reservations = AsyncMock(
            return_value=[_row(tx_key)]
        )
        mock_ledger.x402_invoice_by_addr = AsyncMock(return_value=None)
        mock_ledger.finalize_x402_credit = AsyncMock(return_value=False)
        mock_ledger.release_x402_auth = AsyncMock()

        mock_spec.authorization_burned = MagicMock(return_value=True)
        mock_spec.find_settlement_by_nonce = MagicMock(
            return_value={"tx": settlement_tx, "value": 5_000_000}
        )

        from web.x402 import reconcile_stale_x402
        result = await reconcile_stale_x402()

        assert result == 0
        mock_ledger.finalize_x402_credit.assert_awaited_once()
        mock_ledger.release_x402_auth.assert_not_awaited()


def test_reused_x402_invoice_tracks_settlements_not_credits_twice(ledger, monkeypatch):
    """An old acknowledgement can retire only its own payments."""
    address = "0x" + "ab" * 20
    payer = "0x" + "cd" * 20
    first, second, third = ("0x" + part * 32 for part in ("11", "22", "33"))
    quote = 5_000_000
    nonce = "auth:" + "bb" * 32
    import asyncio

    from web import x402

    # Re-issuing an existing quote after a seed rotation must not expose
    # an address missing from the sweep registry.
    with monkeypatch.context() as rotation:
        rotation.setattr(x402, "_invoice_id", lambda *args: "tip")
        rotation.setattr(x402, "_derive_invoice_address", lambda *_: address)
        assert asyncio.run(x402._resolve_invoice(777, quote, "tip", "", None)) == ("tip", address)
        rotation.setattr(x402, "_derive_invoice_address", lambda *_: "0x" + "12" * 20)
        assert asyncio.run(x402._resolve_invoice(777, quote, "tip", "", None)) is None
    with monkeypatch.context() as fault:
        fault.setattr(ledger, "_queue_x402_sweep", MagicMock(side_effect=RuntimeError("queue failed")))
        with pytest.raises(RuntimeError, match="queue failed"):
            ledger.credit_x402(777, first, quote, payer, address)
    assert not ledger.x402_paid(first)
    assert ledger.total_liabilities() == 0
    assert ledger.credit_x402(777, first, quote, payer, address.upper())
    assert not ledger.credit_x402(777, first, quote, payer, address)
    assert ledger.total_liabilities() == quote
    assert ledger.mark_x402_invoice_swept("tip", [first])
    assert ledger.total_liabilities() == quote
    assert ledger.x402_unswept_credit_total() == 0

    assert ledger.credit_x402(777, second, quote, payer, address)
    assert ledger.reserve_x402_auth(nonce, 777, quote, payer, address)
    assert ledger.x402_unswept_credit_total() == quote
    [snapshot] = ledger.unswept_x402_invoices()
    assert snapshot["settlements"] == [second]
    assert ledger.finalize_x402_credit(nonce, third, 777, quote, payer, address)
    assert ledger.x402_unswept_credit_total() == 2 * quote
    assert ledger.mark_x402_invoice_swept("tip", snapshot["settlements"])
    assert not ledger.mark_x402_invoice_swept("tip", snapshot["settlements"])
    assert ledger.x402_invoice_by_addr(address)["swept_at"] is None
    [remaining] = ledger.unswept_x402_invoices()
    assert remaining["settlements"] == [third]
    assert ledger.x402_unswept_credit_total() == quote
    assert ledger.mark_x402_invoice_swept("tip", [third])
    assert ledger.x402_invoice_by_addr(address)["swept_at"] is not None
    assert ledger.total_liabilities() == 3 * quote


def test_x402_workers_exclude_each_other_during_paywall_sweep(ledger, monkeypatch):
    """Hold the real PG guard while another worker runs and a new sale lands."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from bot import x402_sweep

    owner, price = 777, 5_000_000
    address = "0x" + "ab" * 20
    target = "0x" + "cd" * 20
    first, second = ("0x" + part * 32 for part in ("11", "22"))
    ledger.ensure_user(owner, "owner")
    item = ledger.create_paywall(owner, "Report", price, "content")
    assert ledger.create_x402_invoice("sale", address, owner, price, "paywall", str(item))
    assert ledger.x402_paywall_purchase(owner, item, first, price, "payer", address) == "ok"
    monkeypatch.setattr(x402_sweep, "sync_ledger", ledger)
    started, finish = Event(), Event()

    def hold(invoice_id, pay_addr, pay_to):
        started.set()
        return finish.wait(10)

    send = MagicMock(side_effect=hold)
    monkeypatch.setattr(x402_sweep, "_sweep_one", send)
    with ThreadPoolExecutor(max_workers=1) as workers:
        job = workers.submit(x402_sweep._sweep_locked, target)
        try:
            assert started.wait(5)
            assert x402_sweep._sweep_locked(target) == 0
            assert ledger.x402_paywall_purchase(owner, item, second, price, "payer", address) == "ok"
        finally:
            finish.set()
        assert job.result(timeout=5) == 1
    send.assert_called_once_with("sale", address, target)
    [waiting] = ledger.unswept_x402_invoices()
    assert waiting["settlements"] == [second]
    assert x402_sweep._sweep_locked(target) == 1
    assert not ledger.unswept_x402_invoices()
    assert ledger.total_liabilities() == 2 * price
