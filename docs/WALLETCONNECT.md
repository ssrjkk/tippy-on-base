# Optional mobile wallet QR

The default website uses browser wallets without an external relay. WalletConnect
is only enabled when the self-hosted adapter bundle is present and the server
has a valid `WALLETCONNECT_PROJECT_ID`. It requests an address and message
signature, not an on-chain transfer.

1. Create a Reown project and allowlist your exact public test origin in the dashboard.
2. From the repository root, run `npm ci --prefix integrations/walletconnect`,
   then `npm run build --prefix integrations/walletconnect`. The bundle and
   license notices appear in `web/static`; include them in the origin build
   and, if used, Cloudflare Pages upload. The edge serves only the two exact
   notice paths from the bundle; other text routes still go to the origin.
   Do not commit generated files.
3. Set the public project ID on the server. Set `EXPECTED_CHAIN_ID=84532`
   for a Base Sepolia staging instance. The configuration binds to the server’s
   selected chain, and the adapter refuses a pairing on another chain.
4. Open the site on a separate screen, select “Кошелёк на телефоне · QR”, scan
   in the test wallet and approve only the sign-in message. Check disconnect,
   cancellation, and the error when the wallet doesn't provide the expected
   network. The QR is drawn locally; its pairing URI isn't uploaded to Tippy.

WalletConnect SDK licensing: ship the generated notices and
`walletconnect-license.txt` together with the bundle. Powered by WalletConnect.
See [the Reown Universal Provider documentation](https://docs.reown.com/advanced/providers/universal).
