# Key Rotation & Compromise Runbook — Tippy

## 1. Key Types

| Key | Purpose | Stored in | Rotation frequency |
|---|---|---|---|
| `HOT_WALLET_KEY` | Signs USDC transfers (withdrawals) | `.env` → env var | Every 90 days or on compromise |
| `ORACLE_PRIVATE_KEY` | Signs oracle market resolutions | `.env` → env var | Every 90 days or on compromise |
| Vault owner key | Controls TipBotVault contract | Gnosis Safe multisig | Per Safe policy |
| Vault relayer key | Limited daily withdrawal from vault | `.env` → env var | Every 90 days or on compromise |

## 2. Key Rotation Procedure

### 2.1 Generate New Key

```bash
# Generate new private key (NEVER use online tools)
python3 -c "
from eth_account import Account
acct = Account.create()
print('Address:', acct.address)
print('Private key:', acct.key.hex())
"
```

### 2.2 Rotate HOT_WALLET_KEY

**Before a planned rotation**

1. Pause new withdrawal requests and allow the payout workers to finish.
2. Check both the queue and pending payouts using the [withdrawal queries](OPERATIONS.md#withdrawal-reconciliation).
   Resolve every outstanding row. A transaction with a hash can still settle after a timeout.
3. Save a final solvency snapshot from `GET /api/solvency` while the API is running.
4. Stop the app and recheck the database for requests that raced with shutdown.
   If the outstanding payouts query returns any rows, reconcile them before changing the signing key.

**Rotation steps:**
1. Generate new key (section 2.1)
2. Fund new hot wallet with gas: send ~0.001 ETH from old hot wallet
3. Update `.env`: `HOT_WALLET_KEY=0xNEW_KEY_HERE`
4. Update `WALLET_ENC_KEY` if encryption key also rotates
5. Restore the reserve backing and any required vault relayer permissions before reopening withdrawals.
6. Apply the updated environment and start the app. For Compose, use `docker compose up -d`.
7. Compare `GET /api/solvency` with the saved snapshot and reconcile any differences.
8. For an authorized test, use `/deposit` and then `/withdraw <addr> <amt>`.
   Respect the configured minimum and leave enough balance for the fee. Verify the
   recipient's USDC transfer and the matching completed ledger entry.

**Post-rotation:**
1. Send remaining USDC from old hot wallet to new hot wallet on-chain
2. Verify old hot wallet balance = 0
3. Archive old key (encrypted, offline)
4. Update this runbook's log

### 2.3 Rotate ORACLE_PRIVATE_KEY

1. Generate new key
2. Update `.env`: `ORACLE_PRIVATE_KEY=0xNEW_KEY_HERE`
3. Update contract oracle address: call `setOracle(NEW_ADDRESS)` on OutcomeMarket
4. Verify: `oracleResolve` works from new address

### 2.4 Rotate Vault Relayer Key

1. Generate new key
2. Update `.env` with new relayer key
3. From the **owner** key, call `setRelayer(newAddress)` on TipBotVault. The relayer
   is a separate role: rotating it does not transfer ownership.
4. Verify: `batchDistribute` succeeds from the new relayer and `spentTodayView()`
   still reports the current rolling 24h window.

Ownership is a different operation. `transferOwnership(newOwner)` sets
`pendingOwner`, and `acceptOwnership()` from that address completes it —
**two-step, with no delay enforced by the contract**: both calls can land in the
same block. `cancelOwnershipTransfer()` clears a pending transfer. If a waiting
period is required, it has to come from the owner's own policy (a Safe module) or
from a contract change; the vault does not provide one.

## 3. Compromise Response

### 3.1 Suspected Compromise (Private Key Exposed)

**Immediate (< 5 min):**
1. **STOP THE BOT** — `kill` / `docker compose stop app`
2. Drain hot wallet USDC to cold storage:
   ```bash
   # Use old key to send all USDC to cold wallet
   python3 -c "
   from web3 import Web3
   w3 = Web3(Web3.HTTPProvider('https://mainnet.base.org'))
   # ... send all USDC to cold wallet
   "
   ```
3. Check on-chain balance: `https://basescan.org/address/HOT_WALLET_ADDRESS`
4. If vault exists: revoke relayer permissions immediately

**Recovery (< 1 hour):**
1. Generate new key (section 2.1)
2. Fund new hot wallet with gas
3. Update `.env` with new key
4. Verify solvency: `curl http://localhost:8000/api/solvency`
5. Restart bot
6. Test full flow: deposit → tip → withdraw

**Post-incident (< 24 hours):**
1. Review `suspicious_activity` table for unauthorized withdrawals
2. Review `tx_log` for any unauthorized transactions
3. Check if any user funds were stolen
4. If funds stolen: report to authorities, notify affected users
5. Update runbook with lessons learned
6. Consider external audit of any code changes

### 3.2 Confirmed Compromise (Funds Stolen)

**Immediate:**
1. Stop bot, drain all remaining funds to cold storage
2. Snapshot all balances: `curl http://localhost:8000/api/solvency`
3. Export full `tx_log` for forensic analysis

**Recovery:**
1. Follow section 3.1 recovery steps
2. If on-chain contract compromised: upgrade or deploy new contract
3. Notify all users via Telegram broadcast
4. File police report if applicable

## 4. Emergency Contacts

| Role | Contact | When to call |
|---|---|---|
| Bot operator | ssrjkk | Any key compromise |
| Base support | via Discord | On-chain issues |
| Law enforcement | local authorities | Confirmed theft |

## 5. Audit Log

After any key rotation or compromise response, append to this section:

```
## YYYY-MM-DD — [rotation|compromise]
- Key rotated: HOT_WALLET_KEY
- Reason: scheduled / suspected / confirmed
- Funds at risk: $X
- User impact: none / minimal / major
- Follow-up: [actions taken]
```
