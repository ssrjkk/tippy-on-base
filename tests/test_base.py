"""Base (web3) layer tests with mocked RPC. Crypto (signing) is real."""

import asyncio
import os
import re
import time
import types
from decimal import Decimal

import pytest
from eth_account import Account
from eth_account.messages import encode_defunct
from eth_utils import to_checksum_address
from hexbytes import HexBytes
from web3 import Web3

from bot import base

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://tipbot:tipbot@localhost:5432/tipbot_test"
)


@pytest.fixture()
def real_account():
    return Account.from_key("0x" + "22" * 32)


def _real_eth():
    return base.w3.eth.account  # real local crypto, no network


def _to_wei(value, unit):
    from decimal import Decimal as D

    units = {"wei": 1, "gwei": 10**9, "ether": 10**18}
    return int(D(str(value)) * D(units[unit]))


def _fake_w3(monkeypatch, block=1000, get_logs=None, tx_count=5, base_fee=1_000_000_000):
    eth = types.SimpleNamespace(
        account=_real_eth(),
        block_number=block,
        chain_id=8453,
        get_logs=get_logs or (lambda q: []),
        get_transaction_count=lambda a, p: tx_count,
        get_block=lambda x: {"baseFeePerGas": base_fee, "number": x, "hash": b"\x01" * 32},
        send_raw_transaction=lambda raw: b"\x01" * 32,
    )
    fake = types.SimpleNamespace(eth=eth, to_wei=_to_wei)
    monkeypatch.setattr(base, "w3", fake)
    return fake


def test_hot_wallet_is_checksummed():
    assert base.hot_wallet().startswith("0x")
    assert base.hot_wallet() == to_checksum_address(base.hot_wallet())


def test_recover_signer_roundtrip(real_account):
    msg = "Tippy: link 42:deadbeef"
    sig = base.w3.eth.account.sign_message(
        encode_defunct(text=msg), private_key=real_account.key
    ).signature.hex()
    assert asyncio.run(base.recover_signer(msg, sig)).lower() == real_account.address.lower()


@pytest.mark.parametrize(
    "micro,fee",
    [(1_000_000, 10_000), (1_000, 10), (100, 1), (1, 1), (50, 1), (1_234_567, 12_346)],
)
def test_withdraw_fee_ceiling_and_min(micro, fee):
    assert base.withdraw_fee(micro) == fee


def test_hot_balance_reads_contract(monkeypatch):
    class FakeFunctions:
        def balanceOf(self, addr):
            self.addr = addr
            return self

        def call(self):
            return 5_000_000

    fake_usdc = types.SimpleNamespace(functions=FakeFunctions())
    monkeypatch.setattr(base, "usdc", fake_usdc)
    assert asyncio.run(base.hot_balance()) == 5.0


def test_vault_balance_none_without_vault(monkeypatch):
    monkeypatch.setattr(base.config, "VAULT_ADDRESS", None)
    assert asyncio.run(base.vault_balance()) is None


def test_vault_balance_reads_vault_contract(monkeypatch):
    class FakeFunctions:
        def balanceOf(self, addr):
            self.addr = addr
            return self

        def call(self):
            return 42_500_000

    fake_usdc = types.SimpleNamespace(functions=FakeFunctions())
    monkeypatch.setattr(base, "usdc", fake_usdc)
    monkeypatch.setattr(base.config, "VAULT_ADDRESS", "0x" + "ab" * 20)
    assert asyncio.run(base.vault_balance()) == 42.5
    assert fake_usdc.functions.addr.lower() == "0x" + "ab" * 20


def test_scan_deposits_returns_clean_events(monkeypatch):
    class FakeEth:
        def __init__(self):
            self.logs = [
                {
                    "transactionHash": HexBytes(b"\xaa" * 32),
                    "sender": "0x1111",
                    "value": 123456,
                },
                {
                    "transactionHash": HexBytes(b"\xbb" * 32),
                    "sender": base.EDGE_1,
                    "value": 999,  # mint — must be skipped
                },
                {
                    "transactionHash": HexBytes(b"\xcc" * 32),
                    "sender": "0x2222",
                    "value": 7,
                },
            ]

        def get_logs(self, q):
            return [dict(e, blockNumber=5, blockHash=b"x" * 32, logIndex=i, address=base.USDC)
                    for i, e in enumerate(self.logs)]

    eth = FakeEth()
    fake_w3 = types.SimpleNamespace(eth=eth, to_wei=lambda v, u: v)
    monkeypatch.setattr(base, "w3", fake_w3)

    class FakeEvent:
        def process_log(self, log):
            return {"args": {"from": log["sender"], "to": base.HOT_WALLET, "value": log["value"]}}

    class FakeEvents:
        def Transfer(self):
            return FakeEvent()

    monkeypatch.setattr(base, "usdc", types.SimpleNamespace(events=FakeEvents()))

    deps = base._scan_deposits(1, 10)
    assert len(deps) == 2  # mint skipped
    assert deps[0]["tx_hash"] == "0x" + "aa" * 32
    assert deps[0]["amount_micro"] == 123456
    assert deps[0]["block"] == 5
    assert deps[1]["sender"] == "0x2222"  # mint (EDGE_1) skipped


def test_scan_deposits_retries_unparsable_logs(monkeypatch):
    class FakeEth:
        def get_logs(self, q):
            return [{"transactionHash": HexBytes(b"\xdd" * 32)}]  # no args -> process fails

    fake_w3 = types.SimpleNamespace(eth=FakeEth(), to_wei=lambda v, u: v)
    monkeypatch.setattr(base, "w3", fake_w3)

    class BoomEvent:
        def process_log(self, log):
            raise ValueError("bad log")

    monkeypatch.setattr(base, "usdc", types.SimpleNamespace(events=types.SimpleNamespace(Transfer=lambda: BoomEvent())))
    with pytest.raises(RuntimeError, match="bad log"):
        base._scan_deposits(1, 10)


def test_scan_deposits_real_abi_decode(monkeypatch):
    """Only the RPC call (get_logs) is faked; event decoding is the real web3 ABI."""
    from eth_utils import keccak

    topic0 = "0x" + keccak(text="Transfer(address,address,uint256)").hex()
    from_ = "0x" + "11" * 20
    value = 7_777_777
    log = {
        "address": base.USDC,
        "topics": [
            topic0,
            "0x" + "00" * 12 + from_[2:],
            "0x" + "00" * 12 + base.HOT_WALLET[2:].lower(),
        ],
        "data": Web3.to_hex(value.to_bytes(32, "big")),
        "blockNumber": 500,
        "blockHash": HexBytes(b"\x00" * 32),
        "transactionHash": HexBytes(b"\xab" * 32),
        "transactionIndex": 0,
        "logIndex": 0,
    }

    class FakeEth:
        def get_logs(self, q):
            return [log]

    monkeypatch.setattr(
        base, "w3", types.SimpleNamespace(eth=FakeEth(), to_wei=lambda v, u: v)
    )
    deps = base._scan_deposits(490, 500)
    assert deps == [
        {
            "tx_hash": "0x" + "ab" * 32,
            "sender": Web3.to_checksum_address(from_),
            "amount_micro": value,
            "block": 500, "block_hash": "0x" + "00" * 32, "ambiguous": False,
        }
    ]



_LOG_METADATA = {"block_hash": "0x" + "01" * 32, "ambiguous": False}


class _DepositScanStub:
    def missing_deposits(self, start, end, observed):
        return []


def test_poll_deposits_first_run(monkeypatch):
    fake_w3 = _fake_w3(monkeypatch, block=1000)
    seen = {}

    class FakeLedger(_DepositScanStub):
        def last_block(self):
            return 0

        def set_last_block(self, b):
            seen["last"] = b

        def x402_paid(self, tx):
            return False

        def record_pending(self, tx, sender, amount, block, *, cutoff, block_hash, ambiguous):
            seen["pending"] = (tx, sender, amount)

        def tg_id_of_address(self, addr):
            return None

        def tg_id_of_proxy(self, addr):
            return None

        def pending_matured(self, cutoff=None):
            return []

    monkeypatch.setattr(base, "ledger", FakeLedger())

    scanned = []

    def fake_scan(f, t, *, min_head):
        scanned.append((f, t))
        return [{"tx_hash": "0x" + "ee" * 32, "sender": "0xabc", "amount_micro": 42, "block": f, **_LOG_METADATA}]

    monkeypatch.setattr(base, "_scan_deposits", fake_scan)
    asyncio.run(base.poll_deposits())
    # Cold start backfills from the lookback window (>= 2000 blocks), clamped to block 1.
    # Chunked sweep: [1..1500] then remainder -> last chunk ends at head.
    assert scanned[0] == (1, min(1500, 1000))
    assert scanned[-1][-1] == 1000
    assert seen["last"] == 1000
    assert seen["pending"] == ("0x" + "ee" * 32, "0xabc", 42)


def test_poll_deposits_chunked_sweep_checkpoints_each_chunk(monkeypatch):
    """A big lag is walked in bounded chunks with a checkpoint after each."""
    fake_w3 = _fake_w3(monkeypatch, block=10_000)
    monkeypatch.setattr(base.config, "DEPOSIT_SCAN_CHUNK_BLOCKS", 1500)
    monkeypatch.setattr(base.config, "DEPOSIT_SCAN_MAX_CHUNKS_PER_SWEEP", 40)

    class FakeLedger(_DepositScanStub):
        def __init__(self):
            self.checkpoints = []

        def last_block(self):
            return 6_000

        def set_last_block(self, b):
            self.checkpoints.append(b)

        def x402_paid(self, tx):
            return False

        def record_pending(self, tx, sender, amount, block, *, cutoff, block_hash, ambiguous):
            pass

        def tg_id_of_address(self, addr):
            return None

        def tg_id_of_proxy(self, addr):
            return None

        def pending_matured(self, cutoff=None):
            return []

    fl = FakeLedger()
    monkeypatch.setattr(base, "ledger", fl)

    scanned = []

    def fake_scan(f, t, *, min_head):
        scanned.append((f, t))
        return [{"tx_hash": "0x" + format(len(scanned), "064x"), "sender": "0xabc", "amount_micro": 1, "block": f, **_LOG_METADATA}]

    # A fallback on another chain could answer with no logs. Accepting that
    # answer would checkpoint the whole gap and permanently miss deposits.
    def unavailable(_query):
        raise ConnectionError("primary log service unavailable")

    fake_w3.eth.get_logs = unavailable
    fallback = types.SimpleNamespace(eth=types.SimpleNamespace(
        chain_id=84532, get_logs=lambda _: pytest.fail("queried wrong-chain logs"),
    ))
    monkeypatch.setattr(base.config, "EXPECTED_CHAIN_ID", fake_w3.eth.chain_id)
    monkeypatch.setattr(base, "_RPC_FALLBACKS", ["https://fallback.invalid"])
    monkeypatch.setattr(base, "_make_w3", lambda url: fallback)
    with pytest.raises(RuntimeError, match="EXPECTED_CHAIN_ID"):
        asyncio.run(base.poll_deposits())
    assert fl.checkpoints == []
    fallback.eth.chain_id = fake_w3.eth.chain_id
    fallback.eth.block_number = fake_w3.eth.block_number - 1
    with pytest.raises(RuntimeError, match="behind the scan head"):
        asyncio.run(base.poll_deposits())
    assert fl.checkpoints == []

    monkeypatch.setattr(base, "_scan_deposits", fake_scan)
    asyncio.run(base.poll_deposits())

    # Recheck the last ten blocks of the previous scan.
    assert scanned == [(5991, 7490), (7491, 8990), (8991, 10000)]
    # Checkpoint advanced after every chunk, ending exactly at chain head.
    assert fl.checkpoints == [7490, 8990, 10000]


def test_poll_deposits_chunk_cap_limits_single_sweep(monkeypatch):
    """MAX_CHUNKS_PER_SWEEP bounds one poll; the next poll resumes from checkpoint."""
    fake_w3 = _fake_w3(monkeypatch, block=10_000)
    monkeypatch.setattr(base.config, "DEPOSIT_SCAN_CHUNK_BLOCKS", 1500)
    monkeypatch.setattr(base.config, "DEPOSIT_SCAN_MAX_CHUNKS_PER_SWEEP", 2)

    class FakeLedger(_DepositScanStub):
        def __init__(self):
            self.last = 0

        def last_block(self):
            return self.last

        def set_last_block(self, b):
            self.last = b

        def x402_paid(self, tx):
            return False

        def record_pending(self, tx, sender, amount, block, *, cutoff, block_hash, ambiguous):
            pass

        def tg_id_of_address(self, addr):
            return None

        def tg_id_of_proxy(self, addr):
            return None

        def pending_matured(self, cutoff=None):
            return []

    fl = FakeLedger()
    monkeypatch.setattr(base, "ledger", fl)

    scanned = []

    def fake_scan(f, t, *, min_head):
        scanned.append((f, t))
        return []

    monkeypatch.setattr(base, "_scan_deposits", fake_scan)
    asyncio.run(base.poll_deposits())
    # Only 2 chunks this sweep; checkpoint stops where the cap hit.
    assert scanned == [(8001, 9500), (9501, 10000)]
    assert fl.last == 10_000


def test_poll_deposits_skips_x402_paid_tx(monkeypatch):
    _fake_w3(monkeypatch, block=1000)
    seen = {}

    class FakeLedger(_DepositScanStub):
        def last_block(self):
            return 0

        def set_last_block(self, b):
            seen["last"] = b

        def x402_paid(self, tx):
            return tx == "0x" + "ee" * 32  # this tx was already an x402 tip

        def record_pending(self, tx, sender, amount, block, *, cutoff, block_hash, ambiguous):
            seen["pending"] = (tx, sender, amount)

        def tg_id_of_address(self, addr):
            return None

        def tg_id_of_proxy(self, addr):
            return None

        def pending_matured(self, cutoff=None):
            return []

    monkeypatch.setattr(base, "ledger", FakeLedger())
    monkeypatch.setattr(
        base,
        "_scan_deposits",
        lambda f, t, *, min_head: [
            {"tx_hash": "0x" + "ee" * 32, "sender": "0xabc", "amount_micro": 42, "block": f, **_LOG_METADATA},
            {"tx_hash": "0x" + "ff" * 32, "sender": "0xdef", "amount_micro": 7, "block": f, **_LOG_METADATA},
        ],
    )
    asyncio.run(base.poll_deposits())
    assert seen["pending"] == ("0x" + "ff" * 32, "0xdef", 7)  # only the fresh one


def test_poll_deposits_no_new_blocks(monkeypatch):
    fake_w3 = _fake_w3(monkeypatch, block=1000)

    class FakeLedger(_DepositScanStub):
        def last_block(self):
            return 1000

        def pending_matured(self, cutoff):
            return []

    monkeypatch.setattr(base, "ledger", FakeLedger())

    def fake_scan(f, t, *, min_head):
        raise AssertionError("must not scan")

    monkeypatch.setattr(base, "_scan_deposits", fake_scan)
    monkeypatch.setattr(base.config, "EXPECTED_CHAIN_ID", fake_w3.eth.chain_id)
    asyncio.run(base.poll_deposits())  # No new logs, still retries pending credits.
    assert asyncio.run(base.deposit_cutoff()) == 1000 - base.config.DEPOSIT_CONFIRM_BLOCKS

    # A mismatched primary must fail before reading even the block height.
    fake_w3.eth.chain_id = 84532
    del fake_w3.eth.block_number
    with pytest.raises(RuntimeError, match="EXPECTED_CHAIN_ID"):
        asyncio.run(base.poll_deposits())
    assert asyncio.run(base.deposit_cutoff()) is None


def test_poll_deposits_rescans_recent_blocks_for_reorg(monkeypatch):
    fake_w3 = _fake_w3(monkeypatch, block=500)
    scanned = []
    seen = {}

    class FakeLedger(_DepositScanStub):
        def last_block(self):
            return 495  # only 5 new blocks -> re-scan overlaps the confirm window

        def set_last_block(self, b):
            seen["last"] = b

        def record_pending(self, tx, sender, amount, block, *, cutoff, block_hash, ambiguous):
            pass

        def tg_id_of_address(self, addr):
            return None

        def tg_id_of_proxy(self, addr):
            return None

        def pending_matured(self, cutoff=None):
            return []

    monkeypatch.setattr(base, "ledger", FakeLedger())
    monkeypatch.setattr(
        base,
        "_scan_deposits",
        lambda f, t, *, min_head: (scanned.append((f, t)), [])[1],
    )
    asyncio.run(base.poll_deposits())
    # Blocks 486 through 490 were tentative on the previous pass.
    assert scanned == [(486, 500)]
    assert seen["last"] == 500


def test_poll_deposits_auto_claims_linked(monkeypatch):
    fake_w3 = _fake_w3(monkeypatch, block=500)
    calls = []
    seen = {}

    class FakeLedger(_DepositScanStub):
        def last_block(self):
            return 300

        def set_last_block(self, b):
            seen["last"] = b

        def x402_paid(self, tx):
            return False

        def record_pending(self, tx, sender, amount, block, *, cutoff, block_hash, ambiguous):
            pass

        def tg_id_of_address(self, addr):
            return 777 if addr == "0xowner" else None

        def tg_id_of_proxy(self, addr):
            return None

        def pending_matured(self, cutoff=None):
            # DB pass: the fake "knows" the recorded deposit matured.
            return [{"sender": "0xowner"}]

        def claim_for_sender(self, tg_id, sender, maturity_block=None):
            calls.append((tg_id, sender))
            return [{"tx_hash": "0x1", "amount_micro": 5}]

    monkeypatch.setattr(base, "ledger", FakeLedger())
    monkeypatch.setattr(
        base,
        "_scan_deposits",
        lambda f, t, *, min_head: [{"tx_hash": "0x1", "sender": "0xowner", "amount_micro": 5, "block": f, **_LOG_METADATA}],
    )
    credited = asyncio.run(base.poll_deposits())
    assert calls == [(777, "0xowner")]
    assert seen["last"] == 500
    # The sweep returns exactly what was credited so the watcher can notify.
    assert credited == [{"tg_id": 777, "amount_micro": 5, "tx_hash": "0x1"}]


def test_poll_deposits_defers_credit_until_confirmations(monkeypatch):
    """A deposit in a too-recent block is recorded immediately (so x402 can't
    steal the tx_hash) but NOT credited until it has DEPOSIT_CONFIRM_BLOCKS
    confirmations — crediting a block that may still be reorged would mint
    funds out of thin air."""
    fake_w3 = _fake_w3(monkeypatch, block=500)
    monkeypatch.setattr(base.config, "DEPOSIT_CONFIRM_BLOCKS", 10)
    calls = []
    seen = {}

    class FakeLedger(_DepositScanStub):
        def last_block(self):
            return 498  # scan window overlaps the newest 10 blocks

        def set_last_block(self, b):
            seen["last"] = b

        def x402_paid(self, tx):
            return False

        def record_pending(self, tx, sender, amount, block, *, cutoff, block_hash, ambiguous):
            seen["pending"] = (tx, sender, amount, block)

        def tg_id_of_address(self, addr):
            return 777 if addr == "0xowner" else None

        def tg_id_of_proxy(self, addr):
            return None

        def pending_matured(self, cutoff=None):
            # Deposit block 495 > cutoff 490: must NOT be returned as matured.
            return []

        def claim_for_sender(self, tg_id, sender, maturity_block=None):
            calls.append((tg_id, sender, maturity_block))
            return [{"tx_hash": "0x1", "amount_micro": 5}]

    monkeypatch.setattr(base, "ledger", FakeLedger())
    monkeypatch.setattr(
        base,
        "_scan_deposits",
        lambda f, t, *, min_head: [{"tx_hash": "0x1", "sender": "0xowner", "amount_micro": 5, "block": 495, **_LOG_METADATA}],
    )
    credited = asyncio.run(base.poll_deposits())
    # Recorded (all 10 confirm blocks re-scanned / gap walked), but 495 > 490 cutoff:
    # the callers must not credit it yet.
    assert seen["pending"] == ("0x1", "0xowner", 5, 495)
    assert credited == []
    assert calls == []


def test_poll_deposits_credits_mature_deposit(monkeypatch):
    """Once current - block >= DEPOSIT_CONFIRM_BLOCKS the deposit is credited."""
    fake_w3 = _fake_w3(monkeypatch, block=500)
    monkeypatch.setattr(base.config, "DEPOSIT_CONFIRM_BLOCKS", 10)
    calls = []
    seen = {}

    class FakeLedger(_DepositScanStub):
        def last_block(self):
            return 488  # 488 == 500 - 10 - 2: covers block 489+ -> mature at 490

        def set_last_block(self, b):
            seen["last"] = b

        def x402_paid(self, tx):
            return False

        def record_pending(self, tx, sender, amount, block, *, cutoff, block_hash, ambiguous):
            seen["pending"] = (tx, sender, amount, block)

        def tg_id_of_address(self, addr):
            return 777 if addr == "0xowner" else None

        def tg_id_of_proxy(self, addr):
            return None

        def pending_matured(self, cutoff=None):
            # Deposit block 490 <= cutoff 490: matured, returned for credit.
            return [{"sender": "0xowner"}]

        def claim_for_sender(self, tg_id, sender, maturity_block=None):
            calls.append((tg_id, sender, maturity_block))
            return [{"tx_hash": "0x1", "amount_micro": 5}]

    monkeypatch.setattr(base, "ledger", FakeLedger())
    monkeypatch.setattr(
        base,
        "_scan_deposits",
        lambda f, t, *, min_head: [{"tx_hash": "0x1", "sender": "0xowner", "amount_micro": 5, "block": 490, **_LOG_METADATA}],
    )
    credited = asyncio.run(base.poll_deposits())
    # block 490 <= cutoff 490 -> mature, so claim with the cutoff as maturity gate.
    assert calls == [(777, "0xowner", 490)]
    assert credited == [{"tg_id": 777, "amount_micro": 5, "tx_hash": "0x1"}]


def test_send_usdc_builds_and_sends(monkeypatch):
    fake = _fake_w3(monkeypatch, tx_count=7, base_fee=1_000_000_000)
    monkeypatch.setattr(base.config, "BASE_BUILDER_CODE", "")
    captured = {}

    class FakeTransfer:
        def __init__(self):
            self.kwargs = None

        def build_transaction(self, kwargs):
            self.kwargs = kwargs
            return {**kwargs, "data": b"x", "gas": 60000, "chainId": 8453}

    transfer = FakeTransfer()

    class FakeFunctions:
        def transfer(self, to, amount):
            captured["to"] = to
            captured["amount"] = amount
            return transfer

    monkeypatch.setattr(base, "usdc", types.SimpleNamespace(functions=FakeFunctions()))
    tx_hash = asyncio.run(base.send_usdc("0x" + "33" * 20, 123456))
    assert tx_hash == "0x" + "01" * 32
    assert captured["to"] == to_checksum_address("0x" + "33" * 20)
    assert captured["amount"] == 123456
    assert transfer.kwargs["nonce"] == 7
    assert transfer.kwargs["from"] == base.HOT_WALLET
    assert transfer.kwargs["maxPriorityFeePerGas"] == 10_000_000  # 0.01 gwei
    assert transfer.kwargs["maxFeePerGas"] == 2_000_000_000 + 10_000_000  # base*2 + tip

    # Exercise the real signing path with the optional Base attribution enabled.
    calls = []
    monkeypatch.setattr(base.config, "BASE_BUILDER_CODE", "bc_test")
    fake.eth.estimate_gas = lambda call: calls.append(call) or 61000
    asyncio.run(base.send_usdc("0x" + "33" * 20, 123456))
    suffix = bytes.fromhex("62635f74657374070080218021802180218021802180218021")
    assert len(calls) == 1 and calls[0]["data"] == b"x" + suffix
    assert "gas" not in calls[0]
    tx = {"data": "0x1234", "chainId": 84532, "gas": 60000}
    base._attribute_withdrawal(tx)
    assert tx["data"] == bytes.fromhex("1234") + suffix
    assert tx["gas"] == 61000
    tx = {"data": "0x1234", "chainId": 1}
    base._attribute_withdrawal(tx)
    assert tx == {"data": "0x1234", "chainId": 1}


def test_send_usdc_persists_hash_before_broadcast_on_uncertainty(monkeypatch, tmp_path):
    """BroadcastUncertainError must leave the deterministic hash persisted on the
    withdrawal row, so the pending-watcher's receipt gate (never refund a tx that
    may have landed) settles it instead of blind-refunding a possibly-mined tx."""
    fresh = _pending_ledger(monkeypatch)
    wd_id = _reserve_withdraw(fresh, 777, tx_hash=None)
    fw = _fake_w3(monkeypatch, tx_count=1, base_fee=1_000_000_000)

    class FakeTransfer:
        def __init__(self):
            self.kwargs = None

        def build_transaction(self, kwargs):
            self.kwargs = kwargs
            return {
                "nonce": kwargs["nonce"],
                "from": kwargs["from"],
                "to": "0x" + "33" * 20,
                "value": 0,
                "data": b"\x00",
                "gas": 60000,
                "maxFeePerGas": kwargs["maxFeePerGas"],
                "maxPriorityFeePerGas": kwargs["maxPriorityFeePerGas"],
                "chainId": kwargs["chainId"],
            }

    class FakeFunctions:
        def transfer(self, to, amount):
            return FakeTransfer()

    monkeypatch.setattr(base, "usdc", types.SimpleNamespace(functions=FakeFunctions()))

    def _boom(raw):
        raise ConnectionError("network gone after send")

    fw.eth.send_raw_transaction = _boom
    with pytest.raises(base.BroadcastUncertainError):
        asyncio.run(base._send_usdc_sync("0x" + "33" * 20, 5_000_000, wd_id=wd_id))
    row = fresh._conn.execute(
        "SELECT tx_hash, status FROM tx_log WHERE id = %s", (wd_id,)
    ).fetchone()
    assert row["status"] == "pending"  # still settled by the receipt gate
    assert row["tx_hash"] is not None and row["tx_hash"].startswith("0x")


def test_flush_direct_no_refund_on_uncertain_broadcast(monkeypatch, tmp_path):
    """A broadcast whose result is unknown must NOT refund: the hash is already
    on the row (persisted by _send_usdc_sync pre-broadcast), the sweep marks it
    done. Refunding here while the tx may land = double-pay."""
    fresh = _pending_ledger(monkeypatch)
    wd_id = _reserve_withdraw(fresh, 777)
    row = dict(
        fresh._conn.execute("SELECT * FROM tx_log WHERE id = %s", (wd_id,)).fetchone()
    )

    def _uncertain(to, amt, wd_id=None):
        tx_hash = "0x" + "dd" * 32
        base.ledger.set_withdraw_pending_hash(wd_id, tx_hash)
        raise base.BroadcastUncertainError(tx_hash)

    monkeypatch.setattr(base, "_send_usdc_sync", _uncertain)
    report = base._flush_direct([row])
    assert report == {"flushed": 1, "mode": "direct"}
    row2 = fresh._conn.execute(
        "SELECT status, tx_hash FROM tx_log WHERE id = %s", (wd_id,)
    ).fetchone()
    assert row2["status"] == "pending"  # NOT refunded
    assert row2["tx_hash"] == "0x" + "dd" * 32
    assert fresh.balance(777) == Decimal("0")  # still debited


def test_send_vault_batch_persists_hash_before_broadcast(monkeypatch, tmp_path):
    """The batch tx hash must be on every claimed row BEFORE send_raw_transaction:
    a crash after broadcast with NULL hashes would make the pending watcher blind-
    refund N landed payouts (double-pay)."""
    fresh = _pending_ledger(monkeypatch)
    wd_id = _reserve_withdraw(fresh, 777)
    row = dict(
        fresh._conn.execute("SELECT * FROM tx_log WHERE id = %s", (wd_id,)).fetchone()
    )
    fw = _fake_w3(monkeypatch, tx_count=3, base_fee=1_000_000_000)
    monkeypatch.setattr(base.config, "VAULT_ADDRESS", "0x" + "55" * 20)

    class FakeBatch:
        def build_transaction(self, kwargs):
            return {
                **kwargs,
                "to": "0x" + "44" * 20,
                "value": 0,
                "data": b"x",
                "gas": 500_000,
            }

    class FakeVault:
        class _Functions:
            def batchDistribute(self, recipients, amounts):
                return FakeBatch()

        @property
        def functions(self):
            return self._Functions()

    fw.eth.contract = lambda *a, **k: FakeVault()

    def _boom(raw):
        raise ConnectionError("network gone after send")

    fw.eth.send_raw_transaction = _boom
    with pytest.raises(base.BroadcastUncertainError):
        base._send_vault_batch_sync([row])
    row2 = fresh._conn.execute(
        "SELECT tx_hash FROM tx_log WHERE id = %s", (wd_id,)
    ).fetchone()
    assert row2["tx_hash"] is not None and row2["tx_hash"].startswith("0x")


def test_vault_flush_does_not_exceed_contract_batch_size(monkeypatch):
    """A large backlog should not force a direct fallback or refund."""
    import re
    from pathlib import Path

    contract = (Path(__file__).resolve().parents[1] / "contracts/TipBotVault.sol").read_text(encoding="utf-8")
    limit = int(re.search(r"MAX_BATCH_SIZE = (\d+);", contract).group(1))
    queue = [{"id": n, "amount": 1_000_000, "created_at": 0} for n in range(1, limit + 2)]
    batches = []

    def claim(ids):
        assert ids == [row["id"] for row in queue[:len(ids)]]
        del queue[:len(ids)]
        batches.append(ids)
        return ids

    monkeypatch.setattr(base.config, "VAULT_ADDRESS", "0x" + "55" * 20)
    monkeypatch.setattr(base.ledger, "withdraw_queue", lambda: list(queue))
    monkeypatch.setattr(base.ledger, "claim_withdraw_batch", claim)
    monkeypatch.setattr(base, "_send_vault_batch_sync", lambda rows: "0x" + "12" * 32)
    assert base._flush_withdraw_batch_sync()["flushed"] == limit
    assert base._flush_withdraw_batch_sync()["flushed"] == 1
    assert batches == [list(range(1, limit + 1)), [limit + 1]]


# ---------- pending-withdraw watcher ----------

def _reset_db(ledger) -> None:
    ledger._conn.execute(
        "TRUNCATE users, tx_log, pending_deposits, link_nonces, wallet_links, "
        "bets, bet_positions, last_block, message_authors, reaction_tips, "
        "user_settings, x402_payments, paywall_items, paywall_purchases, "
        "paywall_channels, paywall_subscriptions RESTART IDENTITY"
    )
    ledger._conn.commit()


_ACTIVE_LEDGERS: list = []


def _pending_ledger(monkeypatch):
    from bot.ledger import Ledger

    fresh = Ledger(TEST_DB_URL)
    _reset_db(fresh)
    _ACTIVE_LEDGERS.append(fresh)
    monkeypatch.setattr(base, "ledger", fresh)
    _fake_core_rpcs(monkeypatch)
    return fresh


def _fake_core_rpcs(monkeypatch):
    """Route core's transaction/receipt failover reads to base.w3 (whatever the
    test set it to). The fakes in this file stand in for THE provider; core's
    real fallback pool must never be reached in a unit test."""
    from bot.chain import core as core_mod

    def _receipt(tx_hash, first=None):
        return base.w3.eth.get_transaction_receipt(tx_hash)

    def _tx(tx_hash, first=None):
        return base.w3.eth.get_transaction(tx_hash)

    monkeypatch.setattr(core_mod, "get_transaction_receipt", _receipt)
    monkeypatch.setattr(core_mod, "get_transaction", _tx)


@pytest.fixture(autouse=True)
def _close_pending_ledgers():
    yield
    for led in _ACTIVE_LEDGERS:
        try:
            led.close()
        except Exception:
            pass
    _ACTIVE_LEDGERS.clear()


def _reserve_withdraw(ledger_obj, tg_id, amount_micro=5_000_000, tx_hash=None,
                      status="pending", age=0):
    """Simulate the handler: debit amount+fee, insert a pending withdraw row.

    Mirrors what `Ledger.reserve_withdraw` actually writes, including the paired
    `fee` row keyed by `withdraw_id=N` — that row is the only record of the fee
    that left the balance, and the refund sweep reads it instead of recomputing
    a fee under today's rate.
    """
    fee = base.withdraw_fee(amount_micro)
    ledger_obj._conn.execute(
        "INSERT INTO users (tg_id) VALUES (%s) ON CONFLICT (tg_id) DO NOTHING", (tg_id,)
    )
    ledger_obj._conn.execute(
        "UPDATE users SET balance = balance + %s WHERE tg_id = %s",
        (amount_micro + fee, tg_id),
    )
    ledger_obj._conn.execute(
        "UPDATE users SET balance = balance - %s WHERE tg_id = %s",
        (amount_micro + fee, tg_id),
    )
    cur = ledger_obj._conn.execute(
        "INSERT INTO tx_log (kind, tg_id, counterparty, amount, tx_hash, status, created_at) "
        "VALUES ('withdraw', %s, %s, %s, %s, %s, %s) RETURNING id",
        (tg_id, "0x" + "a" * 40, amount_micro, tx_hash, status, int(time.time()) - age),
    )
    wd_id = int(cur.fetchone()["id"])
    if fee > 0:
        ledger_obj._conn.execute(
            "INSERT INTO tx_log (kind, tg_id, counterparty, amount, note, status) "
            "VALUES ('fee', %s, %s, %s, %s, 'done')",
            (tg_id, "0x" + "a" * 40, fee, f"withdraw_id={wd_id}"),
        )
    ledger_obj._conn.commit()
    return wd_id


class _PayoutEth:
    """The primary provider attests to the transaction at the receipt index."""
    chain_id = base.config.EXPECTED_CHAIN_ID
    block_number = 400 + base.config.DEPOSIT_CONFIRM_BLOCKS

    def __init__(self, tx_hash):
        self.tx_hash = tx_hash

    def get_block(self, height):
        return {"number": height, "hash": b"h" * 32, "transactions": [HexBytes(self.tx_hash)]}

    def get_transaction_receipt(self, tx):
        return {
            "status": 0, "transactionHash": tx, "from": base.HOT_WALLET, "to": base.USDC,
            "blockNumber": 400, "blockHash": b"h" * 32, "transactionIndex": 0, "logs": [],
        }


def test_refund_restores_the_recorded_fee_not_todays_rate(monkeypatch, tmp_path):
    """The pending sweep must give back exactly what was taken.

    `withdraw_fee()` reads `WITHDRAW_FEE_PCT` from the environment, so a refund
    that recomputed the fee after an operator changed the rate would either mint
    the difference out of the vault or quietly keep part of the user's money.
    """
    fresh = _pending_ledger(monkeypatch)
    wd_id = _reserve_withdraw(fresh, 777, tx_hash="0x" + "ae" * 32)

    eth = _PayoutEth("0x" + "ae" * 32)
    monkeypatch.setattr(base, "w3", types.SimpleNamespace(eth=eth))
    monkeypatch.setattr(base.config, "WITHDRAW_FEE_PCT", Decimal("0.05"))
    asyncio.run(base.check_pending_withdraws())
    assert fresh.balance(777) == Decimal("5.050000")  # 5.00 + the 0.05 actually debited
    assert fresh._conn.execute(
        "SELECT status FROM tx_log WHERE id = %s", (wd_id,)
    ).fetchone()["status"] == "refunded"


def test_check_pending_withdraws_refunds_reverted(monkeypatch, tmp_path):
    fresh = _pending_ledger(monkeypatch)
    _reserve_withdraw(fresh, 777, tx_hash="0x" + "aa" * 32)

    eth = _PayoutEth("0x" + "aa" * 32)
    monkeypatch.setattr(base, "w3", types.SimpleNamespace(eth=eth))
    asyncio.run(base.check_pending_withdraws())
    assert fresh.balance(777) == Decimal("5.050000")  # fully refunded
    row = fresh._conn.execute(
        "SELECT status FROM tx_log WHERE kind = 'withdraw'"
    ).fetchone()
    assert row["status"] == "refunded"


def test_check_pending_withdraws_marks_confirmed(monkeypatch, tmp_path):
    fresh = _pending_ledger(monkeypatch)
    _reserve_withdraw(fresh, 777, tx_hash="0x" + "ab" * 32)

    class FakeEth(_PayoutEth):
        def get_transaction_receipt(self, tx):
            return {
                **super().get_transaction_receipt(tx),
                "status": 1,
                "logs": [{
                    "address": base.USDC, "transactionHash": tx, "transactionIndex": 0, "logIndex": 0,
                    "blockNumber": 400, "blockHash": b"h" * 32,
                    "topics": [base._transfer_topic, HexBytes(base.HOT_WALLET).rjust(32, b"\0"),
                               HexBytes("0x" + "aa" * 20).rjust(32, b"\0")],
                    "data": (5_000_000).to_bytes(32, "big"),
                }],
            }

    eth = FakeEth("0x" + "ab" * 32)
    monkeypatch.setattr(base, "w3", types.SimpleNamespace(eth=eth))
    eth.block_number -= 1
    asyncio.run(base.check_pending_withdraws())
    assert fresh.pending_withdraws()  # success is tentative before confirmation depth
    eth.block_number += 1
    asyncio.run(base.check_pending_withdraws())
    assert fresh.balance(777) == Decimal("0")  # stays debited
    row = fresh._conn.execute(
        "SELECT status FROM tx_log WHERE kind = 'withdraw'"
    ).fetchone()
    assert row["status"] == "done"


def test_check_pending_withdraws_missing_hash_on_rpc_stays_pending(monkeypatch):
    """A signed payout may become visible after the timeout. Only a receipt can settle it."""
    fresh = _pending_ledger(monkeypatch)
    tx_hash = "0x" + "cd" * 32
    _reserve_withdraw(fresh, 777, tx_hash=tx_hash, age=3600)
    eth = _PayoutEth(tx_hash)
    reverted = eth.get_transaction_receipt(tx_hash)
    eth.get_transaction_receipt = lambda tx: None
    monkeypatch.setattr(base, "w3", types.SimpleNamespace(eth=eth))
    warnings = []
    monkeypatch.setattr(base.log, "warning", lambda fmt, *args: warnings.append(fmt % args))
    asyncio.run(base.check_pending_withdraws())
    assert any(tx_hash in msg for msg in warnings)
    assert fresh.balance(777) == Decimal("0")
    assert fresh.pending_withdraws()[0]["tx_hash"] == tx_hash
    for response in (
        {"status": 0, "transactionHash": tx_hash},
        {**reverted, "transactionHash": "0x" + "ef" * 32},
        {**reverted, "blockHash": b"j" * 32},
        {**reverted, "transactionIndex": 1},
        {**reverted, "logs": [{}]},
        {**reverted, "from": base.USDC},
    ):
        eth.get_transaction_receipt = lambda tx, response=response: response
        asyncio.run(base.check_pending_withdraws())
        assert fresh.pending_withdraws() and fresh.balance(777) == 0
    eth.get_transaction_receipt = lambda tx: reverted
    eth.chain_id += 1
    asyncio.run(base.check_pending_withdraws())
    assert fresh.pending_withdraws()
    eth.chain_id -= 1
    eth.block_number -= 1
    asyncio.run(base.check_pending_withdraws())
    assert fresh.pending_withdraws()
    eth.block_number += 1
    with monkeypatch.context() as patch:
        patch.setattr(eth, "get_block", lambda n: {"number": n, "hash": b"h" * 32, "transactions": [b"z" * 32]})
        asyncio.run(base.check_pending_withdraws())
        assert fresh.pending_withdraws()
    asyncio.run(base.check_pending_withdraws())
    asyncio.run(base.check_pending_withdraws())
    assert fresh.balance(777) == Decimal("5.05")


def test_check_pending_withdraws_mempool_tx_not_refunded(monkeypatch, tmp_path):
    """A missing receipt does NOT mean the tx is gone: if it still sits in the
    mempool it can confirm later, and refunding it now would double-pay the
    user (on-chain payout + refund). Keep it pending instead."""
    fresh = _pending_ledger(monkeypatch)
    _reserve_withdraw(fresh, 777, tx_hash="0x" + "cd" * 32, age=7200)

    class FakeEth:
        def get_transaction_receipt(self, tx):
            return None  # not mined yet

        def get_transaction(self, tx):
            return {"hash": tx, "blockNumber": None}  # still in the mempool

    monkeypatch.setattr(base, "w3", types.SimpleNamespace(eth=FakeEth()))
    asyncio.run(base.check_pending_withdraws())
    # NOT refunded — the tx may still land.
    assert fresh.balance(777) == Decimal("0")
    assert fresh._conn.execute(
        "SELECT status FROM tx_log WHERE kind = 'withdraw'"
    ).fetchone()["status"] == "pending"


def test_check_pending_withdraws_recent_pending_kept(monkeypatch, tmp_path):
    fresh = _pending_ledger(monkeypatch)
    _reserve_withdraw(fresh, 777, tx_hash="0x" + "ef" * 32, age=10)

    class FakeEth:
        def get_transaction_receipt(self, tx):
            return None

    monkeypatch.setattr(base, "w3", types.SimpleNamespace(eth=FakeEth()))
    asyncio.run(base.check_pending_withdraws())
    assert fresh.balance(777) == Decimal("0")  # still pending, no refund yet


def test_check_pending_withdraws_crash_before_send_refunded(monkeypatch, tmp_path):
    fresh = _pending_ledger(monkeypatch)
    _reserve_withdraw(fresh, 777, tx_hash=None, age=3600)

    class FakeEth:
        def get_transaction_receipt(self, tx):
            raise AssertionError("no tx was ever sent")

    monkeypatch.setattr(base, "w3", types.SimpleNamespace(eth=FakeEth()))
    asyncio.run(base.check_pending_withdraws())
    assert fresh.balance(777) == Decimal("5.050000")  # crash leftover refunded
    assert fresh._conn.execute(
        "SELECT status FROM tx_log WHERE kind = 'withdraw'"
    ).fetchone()["status"] == "refunded"


def test_check_pending_withdraws_rpc_error_handled(monkeypatch, tmp_path):
    fresh = _pending_ledger(monkeypatch)
    _reserve_withdraw(fresh, 777, tx_hash="0x" + "90" * 32, age=3600)

    class FakeEth:
        def get_transaction_receipt(self, tx):
            raise ConnectionError("rpc down")

    monkeypatch.setattr(base, "w3", types.SimpleNamespace(eth=FakeEth()))
    asyncio.run(base.check_pending_withdraws())  # must not raise on RPC error
    # RPC down -> we can't confirm the tx state, so we must NOT refund a
    # withdrawal that may have succeeded on-chain (that would double-pay the
    # user). The row stays pending and is re-checked once RPC recovers.
    assert fresh.balance(777) == 0
    assert fresh._conn.execute(
        "SELECT status FROM tx_log WHERE kind = 'withdraw'"
    ).fetchone()["status"] == "pending"


def test_check_pending_withdraws_legacy_marked_done(monkeypatch, tmp_path):
    fresh = _pending_ledger(monkeypatch)
    _reserve_withdraw(fresh, 777, tx_hash="0x" + "12" * 32, status=None, age=86400)

    class FakeEth:
        def get_transaction_receipt(self, tx):
            raise AssertionError("legacy rows must not hit RPC")

    monkeypatch.setattr(base, "w3", types.SimpleNamespace(eth=FakeEth()))
    asyncio.run(base.check_pending_withdraws())
    assert fresh._conn.execute(
        "SELECT status FROM tx_log WHERE kind = 'withdraw'"
    ).fetchone()["status"] == "done"


def test_refund_withdraw_credits_once_when_called_twice(monkeypatch, tmp_path):
    """Two concurrent refund paths racing on the same row must credit ONCE.

    The pending sweep and a batch fallback can both decide to refund the same
    withdrawn row. refund_withdraw must atomically guard the status flip:
    only the first caller to move the row to 'refunded' gets to credit the
    balance; the loser is a no-op. Without the guard the balance would be
    credited twice (money creation)."""
    fresh = _pending_ledger(monkeypatch)
    wd_id = _reserve_withdraw(fresh, 777, tx_hash=None, status="pending", age=3600)

    first = fresh.refund_withdraw(wd_id, 777, 5_200_000)
    second = fresh.refund_withdraw(wd_id, 777, 5_200_000)

    assert first is True   # the winner applied the refund
    assert second is False  # the loser found the row already 'refunded'
    assert fresh.balance(777) == Decimal("5.200000")  # credited exactly once
    assert fresh._conn.execute(
        "SELECT status FROM tx_log WHERE id = %s", (wd_id,)
    ).fetchone()["status"] == "refunded"


def test_refund_without_any_fee_record_returns_the_principal_only(monkeypatch, tmp_path):
    """Fail-closed half of the rule: no record means no fee is restored.

    Inventing one with `withdraw_fee()` is what let a rate change mint money out
    of the vault, so an unrecorded fee costs the platform nothing and the user
    still gets their principal back — plus a log line to reconcile by hand.
    """
    fresh = _pending_ledger(monkeypatch)
    fresh._conn.execute("INSERT INTO users (tg_id) VALUES (778)")
    fresh._conn.execute("UPDATE users SET balance = 5_050_000 WHERE tg_id = 778")
    cur = fresh._conn.execute(
        "INSERT INTO tx_log (kind, tg_id, counterparty, amount, tx_hash, status, created_at) "
        "VALUES ('withdraw', 778, %s, 5_000_000, %s, 'pending', %s) RETURNING id",
        ("0x" + "a" * 40, "0x" + "af" * 32, int(time.time()) - 10),
    )
    wd_id = int(cur.fetchone()["id"])
    fresh._conn.execute("UPDATE users SET balance = 0 WHERE tg_id = 778")
    fresh._conn.commit()

    eth = _PayoutEth("0x" + "af" * 32)
    monkeypatch.setattr(base, "w3", types.SimpleNamespace(eth=eth))
    monkeypatch.setattr(base.config, "WITHDRAW_FEE_PCT", Decimal("0.05"))
    asyncio.run(base.check_pending_withdraws())
    assert fresh.balance(778) == Decimal("5.000000")  # principal only, never a guessed fee
    assert fresh._conn.execute(
        "SELECT status FROM tx_log WHERE id = %s", (wd_id,)
    ).fetchone()["status"] == "refunded"


# ---------- channel paywall watcher ----------


class _KickBot:
    def __init__(self, members, banned=None, fail_get=False, ban_error=None, ban_error_msg=""):
        self.members = members  # tg_id -> status
        self.banned = banned or []
        self.sent = []
        self.fail_get = fail_get
        self.ban_error = ban_error  # exception class to raise on ban, or None
        self.ban_error_msg = ban_error_msg

    async def get_chat_member(self, chat_id, tg_id):
        if self.fail_get:
            raise ValueError("not found")
        return types.SimpleNamespace(status=self.members.get(tg_id, "left"))

    async def ban_chat_member(self, chat_id, tg_id):
        if self.ban_error is not None:
            if isinstance(self.ban_error_msg, tuple):
                raise self.ban_error(*self.ban_error_msg)
            raise self.ban_error(self.ban_error_msg)
        self.banned.append(tg_id)

    async def unban_chat_member(self, chat_id, tg_id):
        pass

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))


def test_kick_expired_subscriptions(monkeypatch, tmp_path):
    fresh = _pending_ledger(monkeypatch)
    fresh.credit(777, 1_000_000, "deposit")
    fresh.ensure_user(888, "owner")
    fresh.set_paywall_channel(-100123, 888, 400_000)
    fresh.subscribe_channel(-100123, 777)
    # expire the subscription manually
    fresh._conn.execute(
        "UPDATE paywall_subscriptions SET expires_at = %s WHERE chat_id = -100123 AND tg_id = 777",
        (int(time.time()) - 10,),
    )
    fresh._conn.commit()
    bot = _KickBot(members={777: "member"})
    assert asyncio.run(base.kick_expired_channel_subscriptions(bot)) == 1
    assert bot.banned == [777]
    assert fresh.active_channel_subscriptions() == []
    assert any("истекла" in t for _, t in bot.sent)


def test_kick_notice_follows_the_subscribers_language(monkeypatch):
    """The expiry notice was a Russian literal inside the sweep, so an English
    subscriber got Cyrillic at exactly the moment they were losing access."""
    fresh = _pending_ledger(monkeypatch)
    fresh.credit(777, 1_000_000, "deposit")
    fresh.set_setting(777, "lang", "en")
    fresh.ensure_user(888, "owner")
    fresh.set_paywall_channel(-100123, 888, 400_000)
    fresh.subscribe_channel(-100123, 777)
    fresh._conn.execute(
        "UPDATE paywall_subscriptions SET expires_at = %s WHERE chat_id = -100123 AND tg_id = 777",
        (int(time.time()) - 10,),
    )
    fresh._conn.commit()
    bot = _KickBot(members={777: "member"})
    assert asyncio.run(base.kick_expired_channel_subscriptions(bot)) == 1
    text = bot.sent[0][1]
    assert "subscription expired" in text, text
    assert not re.search(r"[а-яА-ЯёЁ]", text), text


def test_kick_skips_active_and_admins(monkeypatch, tmp_path):
    fresh = _pending_ledger(monkeypatch)
    fresh.credit(777, 1_000_000, "deposit")
    fresh.ensure_user(888, "owner")
    fresh.set_paywall_channel(-100123, 888, 400_000)
    fresh.subscribe_channel(-100123, 777)  # active — must be skipped
    fresh._conn.execute(
        "INSERT INTO paywall_subscriptions (chat_id, tg_id, expires_at) VALUES (%s, %s, %s)",
        (-100123, 999, int(time.time()) - 10),
    )
    fresh._conn.commit()
    bot = _KickBot(members={777: "member", 999: "creator"})
    assert asyncio.run(base.kick_expired_channel_subscriptions(bot)) == 0
    assert bot.banned == []
    # admin row dropped without a kick, member row kept
    assert fresh.channel_subscription(-100123, 777) is not None
    assert fresh.channel_subscription(-100123, 999) is None


def test_kick_drops_row_when_user_left(monkeypatch, tmp_path):
    fresh = _pending_ledger(monkeypatch)
    fresh.credit(777, 1_000_000, "deposit")
    fresh.ensure_user(888, "owner")
    fresh.set_paywall_channel(-100123, 888, 400_000)
    fresh.subscribe_channel(-100123, 777)
    fresh._conn.execute(
        "UPDATE paywall_subscriptions SET expires_at = %s WHERE chat_id = -100123 AND tg_id = 777",
        (int(time.time()) - 10,),
    )
    fresh._conn.commit()
    from aiogram.exceptions import TelegramBadRequest

    # user left the channel: the probe and the ban both fail with "not found"
    bot = _KickBot(
        members={}, fail_get=True,
        ban_error=TelegramBadRequest, ban_error_msg=("method", "user not found"),
    )
    assert asyncio.run(base.kick_expired_channel_subscriptions(bot)) == 0
    assert bot.banned == []
    assert fresh.active_channel_subscriptions() == []


def test_kick_keeps_row_when_bot_lost_admin(monkeypatch, tmp_path):
    """The row must survive a bot that lost admin rights: nobody stays in
    the channel for free forever — the kick retries once rights are back."""
    fresh = _pending_ledger(monkeypatch)
    fresh.credit(777, 1_000_000, "deposit")
    fresh.ensure_user(888, "owner")
    fresh.set_paywall_channel(-100123, 888, 400_000)
    fresh.subscribe_channel(-100123, 777)
    fresh._conn.execute(
        "UPDATE paywall_subscriptions SET expires_at = %s WHERE chat_id = -100123 AND tg_id = 777",
        (int(time.time()) - 10,),
    )
    fresh._conn.commit()
    from aiogram.exceptions import TelegramBadRequest

    bot = _KickBot(
        members={}, fail_get=True,
        ban_error=TelegramBadRequest, ban_error_msg="bot is not a member of the channel chat",
    )
    assert asyncio.run(base.kick_expired_channel_subscriptions(bot)) == 0
    assert bot.banned == []
    assert fresh.channel_subscription(-100123, 777) is not None  # still tracked


def test_kick_keeps_row_on_network_error(monkeypatch, tmp_path):
    fresh = _pending_ledger(monkeypatch)
    fresh.credit(777, 1_000_000, "deposit")
    fresh.ensure_user(888, "owner")
    fresh.set_paywall_channel(-100123, 888, 400_000)
    fresh.subscribe_channel(-100123, 777)
    fresh._conn.execute(
        "UPDATE paywall_subscriptions SET expires_at = %s WHERE chat_id = -100123 AND tg_id = 777",
        (int(time.time()) - 10,),
    )
    fresh._conn.commit()
    bot = _KickBot(members={777: "member"}, ban_error=ConnectionError, ban_error_msg="timeout")
    assert asyncio.run(base.kick_expired_channel_subscriptions(bot)) == 0
    assert bot.banned == []
    assert fresh.channel_subscription(-100123, 777) is not None
