import UniversalProvider from '@walletconnect/universal-provider';
import QRCode from 'qrcode';

export async function connectWallet({ projectId, chainId, canvas, onReady, signal }) {
  if (!/^[0-9a-f]{32}$/i.test(projectId) || ![8453, 84532].includes(chainId)) throw new Error('Invalid WalletConnect configuration');
  const chain = 'eip155:' + chainId;
  const provider = await UniversalProvider.init({
    projectId, telemetryEnabled: false,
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
      provider.abortPairingAttempt();
    }
  };
  const onAbort = () => {
    provider.abortPairingAttempt();
    void close();
  };
  signal.addEventListener('abort', onAbort, { once: true });
  provider.on('display_uri', onUri);
  let settled = false;
  try {
    if (signal.aborted) throw new Error('Cancelled');
    if (!provider.session) await provider.connect({
      namespaces: { eip155: {
        chains: [chain], methods: ['personal_sign'], events: [],
        rpcMap: { [chainId]: chainId === 84532 ? 'https://sepolia.base.org' : 'https://mainnet.base.org' },
      } },
    });
    if (signal.aborted) throw new Error('Cancelled');
    const namespace = provider.session?.namespaces?.[chain] || provider.session?.namespaces?.eip155;
    const accounts = (namespace?.accounts || []).filter(
      (account) => typeof account === 'string' && account.startsWith(chain + ':')
        && /^0x[0-9a-f]{40}$/i.test(account.slice(chain.length + 1)),
    ).map((account) => account.slice(chain.length + 1));
    if (!accounts.length || !namespace.methods?.includes('personal_sign')) {
      throw new Error('The wallet did not approve this Base chain and login method');
    }
    const scoped = {
      request: ({ method, params }) => {
        if (method === 'eth_requestAccounts') return Promise.resolve(accounts);
        if (method === 'personal_sign') return provider.request({ method, params }, chain);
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
