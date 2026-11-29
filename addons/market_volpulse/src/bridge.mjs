export function bridge(api) {
  const request = (path, options) =>
    api.extensionRequest('market.volpulse', path, { quiet: true, cache: 'no-store', ...options });
  return {
    view: () => request('v1/view'),
    receipt: requestId => request(`v1/receipts/${requestId}`),
    send: command => request('v1/commands', {
      method: 'POST', body: JSON.stringify(command),
    }),
  };
}

export function requestId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), value => value.toString(16).padStart(2, '0')).join('');
}
