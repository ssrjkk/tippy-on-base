"""Verify deployed EIP-1271 wallets on the configured chain without writing to it."""

from bot import config

_EIP1271_MAGIC = bytes.fromhex('1626ba7e')
_ERC6492_SUFFIX = bytes.fromhex('6492' * 16)
_EIP1271_ABI = [{
    'type': 'function', 'name': 'isValidSignature', 'stateMutability': 'view',
    'inputs': [{'name': 'hash', 'type': 'bytes32'}, {'name': 'signature', 'type': 'bytes'}],
    'outputs': [{'name': 'magicValue', 'type': 'bytes4'}],
}]

def verify_deployed_wallet(address: str, message: str, signature: str) -> bool:
    """Check the linked contract address with a read-only Base RPC call."""
    from eth_account.messages import defunct_hash_message
    from web3 import Web3

    from . import core

    if not signature.startswith('0x') or len(signature) > 2 + 2 * 8192:
        return False
    try:
        sig = bytes.fromhex(signature[2:])
        if len(signature) != 2 + 2 * len(sig) or sig.endswith(_ERC6492_SUFFIX):
            return False
        if not Web3.is_address(address):
            return False
        wallet = Web3.to_checksum_address(address)
        eth = core.w3.eth
        if eth.chain_id != config.EXPECTED_CHAIN_ID or not eth.get_code(wallet):
            return False
        contract = eth.contract(address=wallet, abi=_EIP1271_ABI)
        return contract.functions.isValidSignature(
            defunct_hash_message(text=message), sig
        ).call() == _EIP1271_MAGIC
    except Exception:
        # A reverted validator, invalid response or unavailable RPC never logs in.
        return False
