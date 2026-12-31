"""Base network layer: USDC balance, deposit scanning, withdrawals.

This module is the bot's single chain facade. It keeps the battle-tested
monolithic helpers used by handlers/web/tests (which patch `base.w3` /
`base.usdc` directly), and re-exports the layered `bot.chain.*` toolkit
(`base.core`, `base.prices`, basename/price/DEX readers, ...) so callers and
tests can use the richer primitives. See bot/chain/__init__.py.
"""

import asyncio
import logging
import time
from decimal import ROUND_CEILING, Decimal

from eth_account.messages import encode_defunct
from eth_typing import ChecksumAddress
from hexbytes import HexBytes
from web3 import Web3

from . import config, i18n
from .chain import (  # noqa: F401  (re-exported below as facade surface)
    basenames,
    core,
    dex,
    network,
    prices,
    tokens,
    transactions,
    transfers,
)
from .chain.transfers import _send_lock  # shared hot-wallet send lock
from .ledger import ledger

log = logging.getLogger("tipbot.base")

# ---------------------------------------------------------------------------
# RPC provider with automatic failover
# ---------------------------------------------------------------------------
# Primary RPC from config
_PRIMARY_RPC = config.BASE_RPC_URL

# Optional fallback RPCs: comma-separated URLs in BASE_RPC_FALLBACK_URLS.
_RPC_FALLBACKS: list[str] = [
    u.strip() for u in (getattr(config, "BASE_RPC_FALLBACK_URLS", "") or "").split(",") if u.strip()
]

_ALL_RPC_URLS = [_PRIMARY_RPC, *_RPC_FALLBACKS]


def _make_w3(url: str) -> Web3:
    """Create a Web3 instance with timeout."""
    return Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": config.RPC_TIMEOUT_SECONDS}))


# Build provider list for failover
_w3_providers = [_make_w3(u) for u in _ALL_RPC_URLS]
w3 = _w3_providers[0]

# Primary contract handles (bound to primary provider)
HOT_WALLET = Web3.to_checksum_address(w3.eth.account.from_key(config.HOT_WALLET_KEY).address)
USDC = Web3.to_checksum_address(config.USDC_ADDRESS)
usdc = w3.eth.contract(address=USDC, abi=config.ERC20_ABI)

# Minimal TipBotVault surface used for batch payouts (contracts/TipBotVault.sol).
# The hot wallet is the vault's relayer (see scripts/deploy_vault.py), so it can
# sign batchDistribute; the vault enforces a daily relayer cap + reserve check.
_VAULT_BATCH_ABI = [
    {
        "type": "function",
        "name": "batchDistribute",
        "stateMutability": "nonpayable",
        "constant": False,
        "inputs": [
            {"name": "recipients", "type": "address[]", "internalType": "address[]"},
            {"name": "amounts", "type": "uint256[]", "internalType": "uint256[]"},
        ],
        "outputs": [{"name": "total", "type": "uint256", "internalType": "uint256"}],
    }
]


def _rpc_call(fn, *args, **kwargs):
    """Try `fn` on primary RPC, then fall back to alternatives.

    Returns the result on success, raises the last exception if all fail.
    """
    last_err = None
    for provider in _w3_providers:
        try:
            contract = provider.eth.contract(address=USDC, abi=config.ERC20_ABI)
            return fn(contract, *args, **kwargs)
        except Exception as e:
            last_err = e
            log.debug("RPC %s failed: %s", provider.provider.endpoint_url, e)
            continue
    raise RuntimeError(f"all RPC providers failed: {last_err}")


# NOTE: hot-wallet sends (withdrawals here, gas drips in chain.transfers,
# owner ops in outcome.py) all share transfers._send_lock so two paths can
# never read the same pending nonce concurrently — one lock per module was
# not enough: different locks protected the SAME EOA nonce sequence.


class BroadcastUncertainError(Exception):
    """send_raw_transaction could not confirm whether the tx was broadcast.

    The tx hash was pre-computed from the signed payload BEFORE broadcast, so
    even on a thrown error we know the potential hash. Callers must NEVER
    auto-refund on this error: the tx may have landed in the mempool and later
    confirmed, in which case a refund would double-pay the user. Record the
    hash and let the pending-withdraw watcher settle from the real receipt.
    """

    def __init__(self, tx_hash: str):
        super().__init__(f"broadcast result unknown for tx {tx_hash}")
        self.tx_hash = tx_hash


# Address "0x0000...0000" = mint events; "0x0000...0001" = burn (weird EdgeCase)
EDGE_1 = Web3.to_checksum_address("0x0000000000000000000000000000000000000001")

# The Transfer topic straight off the contract's own ABI: JSON-RPC DATA is
# "0x"-prefixed by definition, and hexbytes 2.0 writes `.hex()` without the
# prefix — a topic built by hand from `.hex()` reaches the node as a bare
# 64-digit string and the node answers an error, not an empty list, so every
# deposit scan fails rather than finding nothing.
_transfer_topic = usdc.events.Transfer.topic


def hot_wallet() -> ChecksumAddress:
    return HOT_WALLET


def balance_micro(balance: Decimal | float) -> int:
    """Keep USDC comparisons exact, rejecting invalid provider responses."""
    value = Decimal(str(balance)).scaleb(config.USDC_DECIMALS)
    if not value.is_finite() or value < 0 or value != value.to_integral_value():
        raise ValueError("Invalid USDC balance")
    return int(value)


def _hot_balance_sync() -> Decimal:
    try:
        micro = usdc.functions.balanceOf(HOT_WALLET).call()
    except Exception:
        # Fallback: try all providers
        micro = _rpc_call(lambda c: c.functions.balanceOf(HOT_WALLET).call())
    return Decimal(micro).scaleb(-config.USDC_DECIMALS)


async def hot_balance() -> Decimal:
    """Async: hot-wallet USDC balance (off the event loop)."""
    return await asyncio.to_thread(_hot_balance_sync)


def _tx_info_sync(tx_hash: str) -> dict | None:
    """Fetch a transaction and decode a USDC transfer out of its input data.

    Returns {'hash', 'from', 'to', 'status', 'value_micro', 'usdc_to'} —
    value/usdc_to are None when the tx is not a plain USDC transfer, status
    is None while the tx is not mined yet.
    """
    try:
        tx = w3.eth.get_transaction(tx_hash)
    except Exception:
        log.warning("get_transaction(%s) failed", tx_hash, exc_info=True)
        return None
    receipt = None
    try:
        receipt = w3.eth.get_transaction_receipt(tx_hash)
    except Exception:
        pass  # not mined yet
    out = {
        "hash": tx_hash,
        "from": str(tx["from"]),
        "to": str(tx["to"]) if tx["to"] else None,
        "status": bool(receipt.get("status")) if receipt is not None else None,
        "value_micro": None,
        "usdc_to": None,
    }
    # decode transfer(address,uint256) selector 0xa9059cbb
    raw = tx.get("input") or b""
    data = bytes(raw).hex() if isinstance(raw, (bytes, bytearray)) else str(raw)
    data = data.lower().removeprefix("0x")
    if data.startswith("a9059cbb") and len(data) >= 8 + 64 * 2 and out["to"] and out["to"].lower() == USDC.lower():
        to_addr = "0x" + data[8 + 24 : 8 + 64][-40:]
        value = int(data[8 + 64 : 8 + 128], 16)
        out["usdc_to"] = Web3.to_checksum_address(to_addr)
        out["value_micro"] = value
    return out


async def tx_info(tx_hash: str) -> dict | None:
    """Async: decode a transaction (off the event loop)."""
    return await asyncio.to_thread(_tx_info_sync, tx_hash)


def _vault_balance_sync() -> Decimal | None:
    """On-chain USDC held by the TipBotVault treasury, or None if not deployed.

    This is the on-chain proof-of-reserves: anyone can re-verify it directly
    on Base (USDC.balanceOf(vault) == totalReserves()).
    """
    if not config.VAULT_ADDRESS:
        return None
    try:
        micro = usdc.functions.balanceOf(Web3.to_checksum_address(config.VAULT_ADDRESS)).call()
    except Exception:
        micro = _rpc_call(lambda c: c.functions.balanceOf(Web3.to_checksum_address(config.VAULT_ADDRESS)).call())
    return Decimal(micro).scaleb(-config.USDC_DECIMALS)


async def vault_balance() -> Decimal | None:
    """Async: on-chain vault balance (off the event loop)."""
    return await asyncio.to_thread(_vault_balance_sync)


def _receive_pool_balance_sync() -> float:
    """USDC sitting in the shared x402 receive pool, or 0.0 if not configured."""
    addr = getattr(config, "X402_RECEIVE_ADDRESS", "") or ""
    if not addr:
        return 0.0
    try:
        micro = usdc.functions.balanceOf(Web3.to_checksum_address(addr)).call()
    except Exception:
        micro = _rpc_call(
            lambda c: c.functions.balanceOf(Web3.to_checksum_address(addr)).call()
        )
    return micro / 10**config.USDC_DECIMALS


async def receive_pool_balance() -> float:
    """Async: USDC in the x402 receive pool (off the event loop)."""
    return await asyncio.to_thread(_receive_pool_balance_sync)


def _check_settlement_chain(provider: Web3) -> None:
    """Use the configured network for deposit and withdrawal evidence."""
    expected = config.EXPECTED_CHAIN_ID
    if expected:
        actual = provider.eth.chain_id
        if actual != expected:
            raise RuntimeError(f"settlement RPC is on chain {actual}, expected {expected} (EXPECTED_CHAIN_ID)")


def _deposit_height() -> int:
    _check_settlement_chain(w3)
    head = w3.eth.block_number
    if type(head) is not int or head < 1:
        raise RuntimeError("invalid deposit head")
    # A manual claim can observe a rollback before the watcher does.
    last = ledger.last_block()
    if head < last:
        log.warning("Deposit chain rolled back from %s to %s", last, head)
        ledger.rewind_deposit_scan(head, head - config.DEPOSIT_CONFIRM_BLOCKS)
    return head


def _scan_deposits(from_block: int, to_block: int, *, min_head: int | None = None) -> list[dict]:
    """Return incoming USDC transfers to the hot wallet.

    Tries the primary RPC first; on failure, falls back to BASE_RPC_FALLBACK_URLS
    in order.  This prevents a single provider outage from silently dropping
    deposits.
    """
    filter_params = {
        "fromBlock": from_block,
        "toBlock": to_block,
        "address": USDC,
        "topics": [_transfer_topic, None, f"0x{'0'*24}{HOT_WALLET[2:].lower()}"],
    }
    last_err = None
    # The sweep validates the primary before reading its height. Validate
    # alternatives before trusting even an empty log result.
    for url in (None, *_RPC_FALLBACKS):
        try:
            provider = w3 if url is None else _make_w3(url)
            if url is not None:
                _check_settlement_chain(provider)
                if provider.eth.block_number < (min_head or to_block):
                    raise RuntimeError("deposit fallback is behind the scan head")
            logs = provider.eth.get_logs(filter_params)
            return _decode_deposits(logs, from_block, to_block)
        except Exception as e:
            # A healthy fallback must supply the entire chunk at the same depth.
            last_err = e
    raise RuntimeError(f"all RPC providers failed for get_logs: {last_err}") from last_err


def _decode_deposits(logs, from_block: int, to_block: int) -> list[dict]:
    """Reject incomplete chunks before a checkpoint can skip any transfer."""
    groups = {}
    seen = {}
    for entry in logs:
        try:
            event = usdc.events.Transfer().process_log(entry)
            args = event["args"]
            block = entry["blockNumber"]
            tx_hash = HexBytes(entry["transactionHash"])
            block_hash = HexBytes(entry["blockHash"])
            index = entry["logIndex"]
            if (entry.get("removed", False) is not False
                    or len(block_hash) != 32 or type(index) is not int or index < 0
                    or type(block) is not int or not max(1, from_block) <= block <= to_block
                    or len(tx_hash) != 32 or entry["address"].lower() != USDC.lower()
                    or args["to"].lower() != HOT_WALLET.lower()):
                raise ValueError("inconsistent transfer evidence")
        except Exception as exc:
            raise ValueError(f"Invalid USDC Transfer in blocks {from_block}..{to_block}: {exc}") from exc
        if args["from"].lower() in (EDGE_1.lower(), "0x" + "0" * 40) or args["value"] == 0:
            continue
        # A hash can contain several transfers. Sum only distinct indices,
        # and never let one sender claim another sender's money by hash.
        tx = Web3.to_hex(tx_hash)
        key = (tx, index)
        evidence = (block, block_hash, args["from"].lower(), args["value"])
        if key in seen:
            if seen[key] != evidence:
                raise ValueError(f"Conflicting Transfer logs for {tx} at index {index}")
            continue
        seen[key] = evidence
        dep = groups.setdefault(tx, {
            "sender": args["from"], "amount_micro": 0, "tx_hash": tx,
            "block": block, "block_hash": Web3.to_hex(block_hash), "ambiguous": False,
        })
        if dep["block"] != block or dep["block_hash"] != Web3.to_hex(block_hash):
            raise ValueError(f"Conflicting deposit blocks for {tx}")
        if dep["sender"].lower() != args["from"].lower():
            dep["ambiguous"] = True
        dep["amount_micro"] += args["value"]
    return list(groups.values())


def _canonical_block(height: int):
    """Anchor even fallback logs and receipts to the primary chain by height."""
    if type(height) is not int or height < 1:
        raise ValueError("invalid settlement block height")
    block = w3.eth.get_block(height)
    if (type(block["number"]) is not int or block["number"] != height
            or not isinstance(block["hash"], (bytes, str))
            or len(HexBytes(block["hash"])) != 32 or not any(HexBytes(block["hash"]))):
        raise RuntimeError(f"Invalid canonical block header at {height}")
    return block


def _reconcile_deposits(start: int, end: int, deposits: list[dict]) -> None:
    """Validate the whole chunk before orphaning rows or accepting new credits."""
    observed = [dep["tx_hash"] for dep in deposits]
    missing = ledger.missing_deposits(start, end, observed) if start <= end else []
    heights = {row["block"] for row in deposits} | {row["block"] for row in missing}
    headers = {n: Web3.to_hex(HexBytes(_canonical_block(n)["hash"])) for n in heights}
    for dep in deposits:
        if headers[dep["block"]] != dep["block_hash"]:
            raise RuntimeError(f"Deposit no longer canonical at block {dep['block']}")
    for row in missing:
        if headers[row["block"]] == row["block_hash"]:
            # Absence in an unchanged block means the log response was incomplete.
            raise RuntimeError(f"Missing deposit in unchanged block {row['block']}")
    for row in missing:
        ledger.mark_deposit_orphaned(row["tx_hash"], row["block_hash"])


def _recover_signer_sync(message: str, signature: str) -> str:
    """Recover the address that signed `message` (ETH personal_sign)."""
    return w3.eth.account.recover_message(
        encode_defunct(text=message), signature=signature
    )


async def recover_signer(message: str, signature: str) -> str:
    """Async: recover signer (off the event loop)."""
    return await asyncio.to_thread(_recover_signer_sync, message, signature)


def withdraw_fee(amount_micro: int) -> int:
    """Withdrawal fee (config, default 1%), at least 1 micro-unit."""
    fee = (Decimal(amount_micro) * config.WITHDRAW_FEE_PCT).to_integral_value(rounding=ROUND_CEILING)
    return max(int(fee), 1)


def _poll_deposits_sync() -> list[dict]:
    """Record incoming transfers and return newly credited deposits for notification.

    Revisit the unconfirmed tail of the previous scan, including after
    downtime. A transfer seen only on a discarded fork cannot mature by age.
    """
    credited: list[dict] = []
    current = _deposit_height()
    cutoff = current - config.DEPOSIT_CONFIRM_BLOCKS
    last = ledger.last_block()
    if not last:
        start = max(1, current - config.DEPOSIT_SCAN_LOOKBACK_BLOCKS + 1)
    elif current == last:
        # A crash can land after checkpointing but before auto-claiming.
        start = current + 1
    else:
        start = max(1, min(last + 1 - config.DEPOSIT_CONFIRM_BLOCKS, cutoff))

    for _ in range(config.DEPOSIT_SCAN_MAX_CHUNKS_PER_SWEEP):
        if start > current:
            break
        chunk_end = min(start + config.DEPOSIT_SCAN_CHUNK_BLOCKS - 1, current)
        deposits = _scan_deposits(start, chunk_end, min_head=current)
        _reconcile_deposits(start, min(chunk_end, cutoff), deposits)
        for dep in deposits:
            if ledger.x402_paid(dep["tx_hash"]):
                continue
            if dep["ambiguous"]:
                log.error("Multiple deposit senders for %s, held for reconciliation", dep["tx_hash"])
            ledger.record_pending(
                dep["tx_hash"], dep["sender"], dep["amount_micro"], dep["block"], cutoff=cutoff,
                block_hash=dep["block_hash"], ambiguous=dep["ambiguous"],
            )
        ledger.set_last_block(chunk_end)
        start = chunk_end + 1

    # Unlinked confirmed deposits stay claimable after the scan moves on.
    for row in ledger.pending_matured(cutoff):
        owner = ledger.tg_id_of_address(row["sender"])
        if owner is None:
            owner = ledger.tg_id_of_proxy(row["sender"])
        if owner is None:
            continue  # unlinked wallet — waits for a manual /claim
        for c in ledger.claim_for_sender(owner, row["sender"], maturity_block=cutoff):
            credited.append(
                {
                    "tg_id": owner,
                    "amount_micro": c["amount_micro"],
                    "tx_hash": c["tx_hash"],
                }
            )
    return credited


async def poll_deposits() -> list[dict]:
    """Async: run one deposit sweep off the event loop."""
    return await asyncio.to_thread(_poll_deposits_sync)


async def deposit_cutoff() -> int | None:
    """Confirmed-deposit cutoff block: current height - DEPOSIT_CONFIRM_BLOCKS.

    Returns None for an unreachable or mismatched chain. Callers must REFUSE to
    credit (a deposit whose confirmation depth cannot be verified may still be
    reorged; crediting it would mint unbacked balance).
    """
    try:
        # NOTE: web3 exposes eth.block_number as a property whose access issues
        # the RPC synchronously, so it must be read INSIDE the worker thread
        # (a bare `to_thread(w3.eth.block_number)` would evaluate it on the
        # event loop and pass an int to to_thread).
        current = await asyncio.to_thread(_deposit_height)
    except Exception:
        return None
    return current - config.DEPOSIT_CONFIRM_BLOCKS


_DISTRIBUTED = Web3.keccak(text="Distributed(address,uint256)")
_SKIPPED = Web3.keccak(text="DistributeSkipped(address,uint256)")


def _event_address(topic) -> str:
    word = HexBytes(topic)
    if len(word) != 32 or any(word[:12]):
        raise ValueError("invalid address topic")
    return Web3.to_checksum_address(word[12:])


def _event_amount(data) -> int:
    word = HexBytes(data)
    if len(word) != 32:
        raise ValueError("invalid USDC amount")
    return int.from_bytes(word, "big")


def _payout_verdicts(tx_hash: str, receipt: dict, rows: list[dict]) -> dict[int, bool]:
    """Validate the entire receipt before settling any row, including repeated destinations."""
    expected_hash = HexBytes(tx_hash)
    if len(expected_hash) != 32 or HexBytes(receipt["transactionHash"]) != expected_hash:
        raise ValueError("receipt hash mismatch")
    if type(receipt["status"]) is not int or receipt["status"] not in (0, 1):
        raise ValueError("unknown receipt status")
    # A revert on a discarded fork can be a success on the surviving chain.
    # Require the same depth as deposits before releasing any reservation.
    _check_settlement_chain(w3)
    height = receipt["blockNumber"]
    head = w3.eth.block_number
    if type(height) is not int or height < 1 or type(head) is not int or head < 1:
        raise ValueError("invalid payout block height")
    if head - height < config.DEPOSIT_CONFIRM_BLOCKS:
        return {}
    block = _canonical_block(height)
    block_hash = HexBytes(block["hash"])
    index = receipt["transactionIndex"]
    if (HexBytes(receipt["blockHash"]) != block_hash or type(index) is not int
            or not 0 <= index < len(block["transactions"])
            or HexBytes(block["transactions"][index]) != expected_hash):
        raise ValueError("payout is not in the canonical block")
    if Web3.to_checksum_address(receipt["from"]) != HOT_WALLET:
        raise ValueError("unexpected withdrawal sender")
    target = Web3.to_checksum_address(receipt["to"])
    direct = target == USDC
    if direct:
        if len(rows) != 1:
            raise ValueError("direct payout must have one withdrawal")
        source = HOT_WALLET
    elif config.VAULT_ADDRESS and target == Web3.to_checksum_address(config.VAULT_ADDRESS):
        source = target
    else:
        raise ValueError("unexpected payout contract")

    if receipt["status"] == 0:
        if receipt["logs"] != []:
            raise ValueError("reverted payout with inconsistent logs")
        return {row["id"]: False for row in rows}

    transfers = []
    outcomes = []
    last_index = -1
    for event in receipt["logs"]:
        if (event.get("removed", False) is not False or HexBytes(event["transactionHash"]) != expected_hash
                or event["blockNumber"] != height or HexBytes(event["blockHash"]) != block_hash
                or event["transactionIndex"] != index or type(event["logIndex"]) is not int
                or event["logIndex"] <= last_index):
            raise ValueError("removed, duplicate or unrelated log")
        last_index = event["logIndex"]
        emitter = Web3.to_checksum_address(event["address"])
        topics = event["topics"]
        if not topics:
            continue
        signature = HexBytes(topics[0])
        if emitter == USDC and signature == HexBytes(_transfer_topic):
            _, sender, receiver = topics
            if _event_address(sender) == source:
                transfers.append((_event_address(receiver), _event_amount(event["data"])))
        elif not direct and emitter == target and signature in (_DISTRIBUTED, _SKIPPED):
            _, receiver = topics
            pair = (_event_address(receiver), _event_amount(event["data"]))
            outcomes.append((pair, signature == _DISTRIBUTED))

    expected = [(Web3.to_checksum_address(r["counterparty"]), int(r["amount"])) for r in rows]
    if direct:
        outcomes = [(expected[0], True)]
    if [pair for pair, _ in outcomes] != expected or [pair for pair, paid in outcomes if paid] != transfers:
        raise ValueError("payout events do not match the withdrawal list and USDC transfers")
    return {row["id"]: paid for row, (_, paid) in zip(rows, outcomes, strict=True)}


def _check_pending_withdrawn_sync() -> None:
    """Keep any signed payout pending until its outcome can be established.

    A missing hash after the timeout can be refunded atomically before send.
    A signed transaction invisible to our RPCs can still be included later.
    """
    now = int(time.time())
    verdicts = {}
    for row in ledger.pending_withdraws():
        wd_id, tg_id = int(row["id"]), int(row["tg_id"])
        tx_hash = row["tx_hash"]
        if row["status"] is None:
            # Legacy rows were recorded only after a successful send.
            ledger.mark_withdraw_done(wd_id, tx_hash or "")
            continue
        expired = now - int(row["created_at"]) > config.WITHDRAW_STUCK_TIMEOUT_SECONDS
        if tx_hash is None:
            if expired:
                _refund_row(wd_id, tg_id, int(row["amount"]) + _row_fee_micro(row),
                            "no hash past the stuck timeout")
            continue
        if tx_hash not in verdicts:
            verdicts[tx_hash] = {}
            try:
                receipt = core.get_transaction_receipt(tx_hash, first=w3)
            except Exception as exc:
                log.warning("withdrawal %s receipt unavailable (%s)", wd_id, type(exc).__name__)
                continue
            if receipt is None:
                if expired:
                    log.warning("withdrawal %s still awaiting receipt for %s, reconcile before retry", wd_id, tx_hash)
                continue
            # Include completed siblings after a restart. The vault emits one
            # outcome per recipient in the same order as the original batch.
            rows = ledger.withdrawals_by_hash(tx_hash)
            try:
                verdicts[tx_hash] = _payout_verdicts(tx_hash, receipt, rows)
            except Exception as exc:
                # RPC failures during canonicality checks must leave every sibling pending.
                log.error("withdrawal %s receipt unresolved for %s (%s)", wd_id, tx_hash, type(exc).__name__)
                continue
        paid = verdicts[tx_hash].get(wd_id)
        if paid is True:
            ledger.mark_withdraw_done(wd_id, tx_hash)
        elif paid is False:
            _refund_row(wd_id, tg_id, int(row["amount"]) + _row_fee_micro(row),
                        "reverted or skipped payout", expected_hash=tx_hash)


async def check_pending_withdraws() -> None:
    """Async: run the pending-withdrawal refund sweep off the event loop."""
    await asyncio.to_thread(_check_pending_withdrawn_sync)


def _assert_send_chain() -> None:
    """Refuse to sign/broadcast a money-move against a chain-misconfigured RPC.

    Checks the LOCAL provider actually building the tx (base.w3) against
    EXPECTED_CHAIN_ID, not core.w3: base.w3 is what stamps `chainId` into the
    signed payload (and is tried first for broadcast), so a wrong sticker
    there would put real funds on the wrong network.
    """
    expected = config.EXPECTED_CHAIN_ID
    if expected and w3.eth.chain_id != expected:
        raise RuntimeError(
            f"RPC is on chain {w3.eth.chain_id}, expected {expected} "
            "(EXPECTED_CHAIN_ID) — refusing to sign"
        )


def _attribute_withdrawal(tx: dict) -> None:
    """Append ERC-8021 schema 0 only to the two known ABI withdrawal calls."""
    if not config.BASE_BUILDER_CODE or tx["chainId"] not in (8453, 84532):
        return
    code = config.BASE_BUILDER_CODE.encode("ascii")
    suffix = code + bytes((len(code), 0)) + bytes.fromhex("8021" * 8)
    data = tx["data"]
    payload = Web3.to_bytes(hexstr=data) if isinstance(data, str) else bytes(data)
    tx["data"] = payload + suffix
    # build_transaction estimated the original calldata. Estimate the final call
    # without the old gas cap and retain any larger limit supplied by the builder.
    call = {k: v for k, v in tx.items() if k != "gas"}
    tx["gas"] = max(tx.get("gas", 0), w3.eth.estimate_gas(call))


def _send_usdc_sync(to_address: str, amount_micro: int, wd_id: int | None = None) -> str:
    """Internal sync send USDC from hot wallet. Returns tx hash. Raises on failure.

    Serialized by a process lock so two concurrent withdrawals never pick the
    same nonce (which would silently replace one tx with the other).

    When `wd_id` is given, the deterministic tx hash is PERSISTED on the
    withdrawal row BEFORE broadcast: a post-broadcast DB failure or crash must
    never leave the row as pending-with-NULL-hash, because the pending-withdraw
    watcher would then blindly refund a landed tx (double-pay).
    """
    acct = w3.eth.account.from_key(config.HOT_WALLET_KEY)
    with _send_lock:
        # Never sign/broadcast a money-move against a misconfigured RPC (e.g.
        # Base Sepolia instead of Base mainnet): live `w3.eth.chain_id` would
        # be baked into the tx and real funds could land on the wrong chain.
        _assert_send_chain()
        nonce = core.get_transaction_count(HOT_WALLET, first=w3)
        base_fee = core.get_latest_base_fee(first=w3)
        # Priority tip 0.01 gwei (Base's practical floor; 0.001 gwei can be too
        # low and delay confirmation of the withdrawal). The
        # max fee leaves ~2x headroom over the current base fee so a short fee
        # spike right after building the tx doesn't orphan it.
        priority = w3.to_wei("0.01", "gwei")
        max_fee = base_fee * 2 + priority
        tx = usdc.functions.transfer(
            Web3.to_checksum_address(to_address), amount_micro
        ).build_transaction(
            {
                "from": HOT_WALLET,
                "nonce": nonce,
                "maxPriorityFeePerGas": priority,
                "maxFeePerGas": max_fee,
                "chainId": w3.eth.chain_id,
            }
        )
        _attribute_withdrawal(tx)
        signed = acct.sign_transaction(tx)
        # Pre-compute the tx hash before broadcast: it is deterministically
        # derivable from the signed payload. If broadcast then throws (timeout,
        # connection drop) we still KNOW the potential hash — without this, a
        # late-confirming tx would be double-paid by an immediate refund.
        tx_hash = "0x" + Web3.keccak(signed.raw_transaction).hex()
        if wd_id is not None:
            ledger.set_withdraw_pending_hash(wd_id, tx_hash)
        try:
            raw = core.send_raw_transaction(signed.raw_transaction, first=w3)
        except Exception:
            raise BroadcastUncertainError(tx_hash) from None
        return tx_hash if wd_id is not None else "0x" + raw.hex()


async def send_usdc(to_address: str, amount_micro: int) -> str:
    """Async wrapper: send USDC from hot wallet without blocking the event loop.

    Runs the synchronous web3 transaction building + signing + sending in a
    separate thread via asyncio.to_thread, so the bot's event loop stays
    responsive during the ~10s RPC call.
    """
    return await asyncio.to_thread(_send_usdc_sync, to_address, amount_micro)


# ---------------------------------------------------------------------------
# Withdraw batching (P1): /withdraw enqueues; a watcher flushes the queue in a
# single TipBotVault.batchDistribute tx (one on-chain tx for many recipients),
# saving gas vs. N direct transfers. See docs/ARCHITECTURE.md, "On-chain".
# ---------------------------------------------------------------------------

def _row_fee_micro(row: dict) -> int:
    """Fee debited with this withdrawal: `fee=<micro>` in its note, else the
    paired `fee` row, else nothing.

    Never `withdraw_fee(amount)`: that reads TODAY's rate, so refunding an old
    row after `WITHDRAW_FEE_PCT` changed would credit money nobody paid (or
    short-change one who did). A withdrawal with no fee record at all is an
    anomaly worth a log line, and the principal is still returned in full.
    """
    note = row.get("note") or ""
    if note.startswith("fee="):
        try:
            return int(note.split("=", 1)[1])
        except (ValueError, IndexError):
            pass
    paired = ledger.fee_for_withdraw(int(row["id"]))
    if paired is not None:
        return int(paired)
    log.warning("withdraw %s has no fee record; refunding principal only", row["id"])
    return 0


def _refund_row(
    wd_id: int, tg_id: int, total_micro: int, why: str, *, expected_hash: str | None = None
) -> bool:
    """Refund a withdraw row and record whether the ledger actually moved money.

    `refund_withdraw` returns False when the row was already terminal, so a line
    that said "refunding" either way would tell an operator about a credit that
    never happened — the one fact a double-pay investigation turns on."""
    applied = ledger.refund_withdraw(wd_id, tg_id, total_micro, expected_hash=expected_hash)
    if applied:
        log.info("withdraw %s refunded (%s)", wd_id, why)
    else:
        log.warning("withdraw %s changed state, nothing refunded (%s)", wd_id, why)
    return applied


def _refund_rows(rows: list[dict]) -> None:
    """Refund claimed rows that can never be sent (vault failure, no fallback)."""
    for r in rows:
        _refund_row(int(r["id"]), int(r["tg_id"]),
                    int(r["amount"]) + _row_fee_micro(r), "row could never be sent")


def _batch_must_flush(queue: list[dict], now: int) -> bool:
    """True when ANY flush threshold is met (time / count / amount)."""
    oldest = min(int(r["created_at"]) for r in queue)
    total = sum(int(r["amount"]) for r in queue)
    amount_micro = int(
        (config.WITHDRAW_BATCH_FLUSH_USDC * Decimal(10**config.USDC_DECIMALS)).to_integral_value(
            rounding=ROUND_CEILING
        )
    )
    return (
        (now - oldest) >= config.WITHDRAW_BATCH_FLUSH_SECONDS
        or len(queue) >= config.WITHDRAW_BATCH_FLUSH_COUNT
        or total >= amount_micro
    )


def _send_vault_batch_sync(rows: list[dict]) -> str:
    """Send one TipBotVault.batchDistribute tx from the hot wallet (vault relayer).

    Returns the tx hash; raises BroadcastUncertainError when broadcast could not
    confirm, or a plain Exception on revert/insufficient reserves etc.
    """
    recipients = [Web3.to_checksum_address(r["counterparty"]) for r in rows]
    amounts = [int(r["amount"]) for r in rows]
    vault = w3.eth.contract(
        address=Web3.to_checksum_address(config.VAULT_ADDRESS), abi=_VAULT_BATCH_ABI
    )
    acct = w3.eth.account.from_key(config.HOT_WALLET_KEY)
    with _send_lock:
        # Same guard as _send_usdc_sync: a multi-recipient batchDistribute is
        # the largest money move in the system, so a chain-misconfigured RPC
        # must never get a signed-then-broadcast batch on the wrong chain.
        _assert_send_chain()
        nonce = core.get_transaction_count(HOT_WALLET, first=w3)
        base_fee = core.get_latest_base_fee(first=w3)
        priority = w3.to_wei("0.01", "gwei")
        max_fee = base_fee * 2 + priority
        tx = vault.functions.batchDistribute(recipients, amounts).build_transaction(
            {
                "from": HOT_WALLET,
                "nonce": nonce,
                "maxPriorityFeePerGas": priority,
                "maxFeePerGas": max_fee,
                "chainId": w3.eth.chain_id,
            }
        )
        _attribute_withdrawal(tx)
        signed = acct.sign_transaction(tx)
        tx_hash = "0x" + Web3.keccak(signed.raw_transaction).hex()
        # Persist the batch hash BEFORE broadcast: a post-broadcast DB failure
        # or crash must never leave the claimed rows pending-with-NULL-hash,
        # which the pending-watcher would blindly refund at timeout (double-pay
        # of a landed batch).
        ledger.set_withdraw_batch_hash([int(r["id"]) for r in rows], tx_hash)
        try:
            core.send_raw_transaction(signed.raw_transaction, first=w3)
        except Exception:
            raise BroadcastUncertainError(tx_hash) from None
        return tx_hash


def _flush_direct(rows: list[dict]) -> dict:
    """No-vault fallback: send each queued row via the direct hot-wallet path."""
    sent = 0
    for r in rows:
        wd_id, to, amt = int(r["id"]), r["counterparty"], int(r["amount"])
        # Both an RPC acknowledgement and a timeout leave the precomputed
        # hash pending. Only the receipt watcher can confirm or refund it.
        try:
            _send_usdc_sync(to, amt, wd_id=wd_id)
        except BroadcastUncertainError:
            pass
        except Exception as e:
            log.warning("direct batch withdraw %s failed (%s)", wd_id, e)
            _refund_row(wd_id, int(r["tg_id"]), amt + _row_fee_micro(r),
                        "direct send raised")
            continue
        sent += 1
    return {"flushed": sent, "mode": "direct"}


def _flush_withdraw_batch_sync() -> dict:
    """One flush sweep of the queued-withdraw batch. Returns a result report."""
    queue = ledger.withdraw_queue()
    if not queue:
        return {"flushed": 0, "mode": "none"}
    now = int(time.time())
    if not _batch_must_flush(queue, now):
        return {"flushed": 0, "mode": "waiting"}

    # TipBotVault.MAX_BATCH_SIZE is a hard contract limit. Leave the tail
    # queued for later sweeps instead of reverting or falling back to N sends.
    if config.VAULT_ADDRESS:
        queue = queue[:100]
    claimed = ledger.claim_withdraw_batch([int(r["id"]) for r in queue])
    if not claimed:
        return {"flushed": 0, "mode": "none"}
    claimed_set = set(claimed)
    claimed_rows = [r for r in queue if int(r["id"]) in claimed_set]

    if config.VAULT_ADDRESS:
        try:
            tx_hash = _send_vault_batch_sync(claimed_rows)
            # hash was persisted pre-broadcast inside _send_vault_batch_sync
            return {"flushed": len(claimed), "mode": "vault", "tx_hash": tx_hash}
        except BroadcastUncertainError as e:
            return {"flushed": len(claimed), "mode": "vault_uncertain", "tx_hash": e.tx_hash}
        except Exception as e:
            log.warning("vault batchDistribute failed (%s); %s", e,
                        "direct fallback" if config.WITHDRAW_BATCH_FALLBACK_DIRECT
                        else "refunding claimed")
            if not config.WITHDRAW_BATCH_FALLBACK_DIRECT:
                _refund_rows(claimed_rows)
                return {"flushed": 0, "mode": "vault_failed_refunded", "error": str(e)}
            result = _flush_direct(claimed_rows)
            result["mode"] = "direct_fallback"
            return result

    return _flush_direct(claimed_rows)


async def flush_withdraw_batch() -> dict:
    """Async: run one batch-flush sweep off the event loop."""
    return await asyncio.to_thread(_flush_withdraw_batch_sync)


async def kick_expired_channel_subscriptions(bot) -> int:
    """Kick users whose paid channel access expired. Returns the number kicked.

    A subscription row is dropped ONLY when the user is provably gone (left,
    kicked, chat deleted) or is an admin of the channel. If the bot lost
    admin rights (or the network failed) the row is kept and the kick retries
    next cycle — otherwise a dropped row would leave the user inside the
    channel for free forever, and a re-purchase would silently re-arm access
    they already had.
    """
    from aiogram.exceptions import TelegramBadRequest

    now = time.time()
    kicked = 0
    for sub in ledger.active_channel_subscriptions():
        if int(sub["expires_at"]) > now:
            continue
        chat_id, tg_id = int(sub["chat_id"]), int(sub["tg_id"])
        try:
            member = await bot.get_chat_member(chat_id, tg_id)
            if member.status in ("administrator", "creator"):
                ledger.expire_channel_subscription(chat_id, tg_id)
                continue
        except Exception:
            pass  # probe may fail — the ban itself decides below
        try:
            await bot.ban_chat_member(chat_id, tg_id)
            await bot.unban_chat_member(chat_id, tg_id)
        except TelegramBadRequest as e:
            msg = str(getattr(e, "message", ""))
            if ("not found" in msg or "NOT_PARTICIPANT" in msg
                    or "chat not found" in msg or "CHAT_NOT_FOUND" in msg):
                # the user is no longer in the channel (or it is gone)
                ledger.expire_channel_subscription(chat_id, tg_id)
            # otherwise (bot lost admin rights, ...) — keep the row, retry later
            continue
        except Exception:
            continue  # network hiccup — keep the row, retry later
        kicked += 1
        ledger.expire_channel_subscription(chat_id, tg_id)
        try:
            lang = (ledger.get_settings(tg_id)).get('lang', i18n.DEFAULT_LANG)
            await bot.send_message(tg_id, i18n.t(lang, 'paywall_sub_expired'))
        except Exception as e:
            log.info("subscription-expiry notice never reached %s: %s", tg_id, e)
    return kicked


# ---------------------------------------------------------------------------
# bot.chain facade surface
#
# Re-export the layered chain toolkit so callers can reach both the plain
# module objects (`base.core`, `base.prices`, ...) for mocking/reads and the
# ready-made sync primitives (`base.assert_base_chain_sync`, `base.namehash`,
# `base.feed_price_sync`, ...). The monolithic helpers above are kept
# untouched for the handlers and existing tests that patch `base.w3`/`base.usdc`.
# ---------------------------------------------------------------------------

# The sync functions read the *chain.core* provider (`base.core.w3`), so tests
# patch `base.core.w3` / `base.core._contract_read` / `base.prices._feed_read`.
assert_base_chain_sync = network.assert_base_chain_sync
nonce_sync = network.nonce_sync
is_contract_sync = network.is_contract_sync
get_block_sync = network.get_block_sync
eip1559_fees_sync = network.eip1559_fees_sync
eip1559_fees = network.eip1559_fees
clear_network_caches = network.clear_network_caches

wait_for_tx_sync = transactions.wait_for_tx_sync
tx_status = transactions.tx_status
wait_for_tx = transactions.wait_for_tx

_send_token_sync = transfers._send_token_sync
_approve_token_sync = transfers._approve_token_sync
_send_eth_sync = transfers._send_eth_sync

token_meta_sync = tokens.token_meta_sync
_token_meta_cache = tokens._token_meta_cache
token_balance_sync = tokens.token_balance_sync
token_allowance_sync = tokens.token_allowance_sync
erc20_total_supply_sync = tokens.erc20_total_supply_sync

feed_price_sync = prices.feed_price_sync
l2_sequencer_ok_sync = prices.l2_sequencer_ok_sync
price_cache_clear = prices.price_cache_clear


def get_eth_price_usd_sync() -> float | None:
    """ETH/USD from the Chainlink feed on Base. None if unavailable/stale."""
    return feed_price_sync(config.CHAINLINK_ETH_USD_FEED)


def get_usdc_price_usd_sync() -> float | None:
    """USDC/USD from the Chainlink feed on Base (~1.00; deviation is a red flag)."""
    return feed_price_sync(
        config.CHAINLINK_USDC_USD_FEED,
        max_age_seconds=config.USDC_PRICE_FEED_MAX_AGE_SECONDS,
    )

namehash = basenames.namehash
is_basename = basenames.is_basename
resolve_basename_sync = basenames.resolve_basename_sync
reverse_basename_sync = basenames.reverse_basename_sync
basename_available_sync = basenames.basename_available_sync

aerodrome_quote_sync = dex.aerodrome_quote_sync
usdc_to_eth_quote_sync = dex.usdc_to_eth_quote_sync
usdc_to_eth_quote = dex.usdc_to_eth_quote_sync
