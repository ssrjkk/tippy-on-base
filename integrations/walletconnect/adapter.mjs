import { EthereumProvider } from '@walletconnect/ethereum-provider';
import QRCode from 'qrcode';

export async function connectWallet({ projectId, chainId, canvas, onReady, signal }) {
  if (!/^[0-9a-f]{32}$/i.test(projectId) || ![8453, 84532].includes(chainId)) throw new Error('Invalid WalletConnect configuration');
  const provider = await EthereumProvider.init({
    projectId, optionalChains: [chainId], optionalMethods: ['personal_sign'], optionalEvents: [],
    rpcMap: { [chainId]: chainId === 84532 ? 'https://sepolia.base.org' : 'https://mainnet.base.org' },
    showQrModal: false, telemetryEnabled: false,
    metadata: {
      name: 'Tippy', description: 'Sign in to Tippy with a Base wallet',
      url: location.origin, icons: [location.origin + '/tippy-brand.png'],
    },
  });
  const close = async () => {
    if (provider.session) {
      try { await provider.disconnect(); } catch (_) { /* Session may already be gone. */ }
    }
  };
  const onUri = async (uri) => {
    if (signal.aborted || typeof uri !== 'string' || !uri.startsWith('wc:')) return;
    try {
      await QRCode.toCanvas(canvas, uri, { width: 220, margin: 3, errorCorrectionLevel: 'M' });
      if (!signal.aborted) onReady();
    } catch (_) {
      void close();
    }
  };
  const onAbort = () => { void close(); };
  signal.addEventListener('abort', onAbort, { once: true });
  provider.on('display_uri', onUri);
  let settled = false;
  try {
    if (signal.aborted) throw new Error('Cancelled');
    if (!provider.session) await provider.connect();
    if (signal.aborted) throw new Error('Cancelled');
    if (Number(await provider.request({ method: 'eth_chainId' })) !== chainId) {
      throw new Error('Выбранный кошелёк не подтвердил нужную сеть Base.');
    }
    // The site may only read the approved address and request a login signature.
    // It never forwards transfers or arbitrary JSON-RPC methods to the pairing.
    const scoped = {
      request: ({ method, params }) => {
        if (method === 'eth_requestAccounts') return provider.request({ method: 'eth_accounts' });
        if (method === 'personal_sign') return provider.request({ method, params });
        throw new Error('Unsupported authentication method');
      },
      close,
    };
    settled = true;
    return scoped;
  } finally {
    provider.removeListener('display_uri', onUri);
    signal.removeEventListener('abort', onAbort);
    if (!settled) await close();
  }
}
