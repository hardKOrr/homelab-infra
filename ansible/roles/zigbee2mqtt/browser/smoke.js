// Run against the app endpoint; the shared wiring check covers the forward-auth route.
module.exports = async ({ page, step, url }) => {
  await step('frontend renders the coordinator', async () => {
    const response = await page.goto(url);
    if (!response.ok()) throw new Error('Frontend HTTP request failed');
    await page.getByRole('link', { name: /settings/i }).first().waitFor();
  });
  await step('frontend WebSocket reports the bridge online', async () => {
    const online = await page.evaluate(() => new Promise((resolve, reject) => {
      const endpoint = new URL('api', window.location.href);
      endpoint.protocol = endpoint.protocol === 'https:' ? 'wss:' : 'ws:';
      const socket = new WebSocket(endpoint);
      const timeout = setTimeout(() => { socket.close(); reject(new Error('Bridge state unavailable')); }, 15000);
      socket.onmessage = ({ data }) => {
        const message = JSON.parse(data);
        if (message.topic !== 'bridge/state') return;
        clearTimeout(timeout);
        socket.close();
        resolve(message.payload.state === 'online');
      };
      socket.onerror = () => { clearTimeout(timeout); reject(new Error('Frontend WebSocket failed')); };
    }));
    if (!online) throw new Error('Coordinator bridge is offline');
  });
};
