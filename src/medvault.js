// MedVault integration: chat login is the only login.
//  - GET /medvault/            -> (chat session required) signs a 60-second token and sends the browser to MedVault's /sso
//  - everything else under /medvault is forwarded to the MedVault service running on MEDVAULT_URL
//  - /medvault/s/<token> (doctor share links), /static and /closed stay public, exactly as in the standalone app
const http = require('http');
const https = require('https');
const crypto = require('crypto');
const S = require('./security');

const UPSTREAM = new URL(process.env.MEDVAULT_URL || 'http://127.0.0.1:5000');
const MEDVAULT_ORIGIN = UPSTREAM.origin;
const SECRET = process.env.MEDVAULT_SSO_SECRET || '';
const PUBLIC_PREFIXES = ['/s/', '/static/', '/closed', '/sso'];

const b64 = (b) => Buffer.from(b).toString('base64url');

function signToken(user) {
  const payload = b64(JSON.stringify({
    email: user.email, name: user.full_name,
    exp: Math.floor(Date.now() / 1000) + 60, n: crypto.randomBytes(8).toString('hex'),
  }));
  const sig = crypto.createHmac('sha256', SECRET).update(payload).digest('base64url');
  return `${payload}.${sig}`;
}

const page = (res, status, body) => res.status(status).set('Cache-Control', 'no-store').type('html')
  .send(`<!doctype html><meta charset="utf-8"><body><main>${body}</main></body>`);

function proxy(req, res) {
  const headers = { ...req.headers };
  delete headers.host; delete headers.connection;
  // MedVault only ever sees its own cookie, never the chat session cookie.
  const own = String(req.headers.cookie || '').split(/;\s*/).filter((c) => c.startsWith('medvault_session='));
  if (own.length) headers.cookie = own.join('; '); else delete headers.cookie;
  headers['x-forwarded-for'] = req.ip;
  headers['x-forwarded-proto'] = req.protocol;
  headers['x-forwarded-host'] = req.get('host');
  headers['x-forwarded-prefix'] = '/medvault';

  const isHttps = UPSTREAM.protocol === 'https:';
  const client = isHttps ? https : http;
  const port = UPSTREAM.port || (isHttps ? 443 : 80);

  const up = client.request({
    hostname: UPSTREAM.hostname, port, method: req.method, path: req.url, headers,
  }, (ur) => {
    const out = { ...ur.headers };
    delete out['content-security-policy'];
    delete out['x-frame-options'];
    res.status(ur.statusCode);
    for (const [k, v] of Object.entries(out)) res.setHeader(k, v);
    res.setHeader('Content-Security-Policy', [
      "default-src 'self'",
      "script-src 'self' 'unsafe-inline'",
      "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
      "font-src https://fonts.gstatic.com",
      "img-src 'self' data: blob:",
      `connect-src 'self' ${MEDVAULT_ORIGIN}`,
      `frame-src 'self' ${MEDVAULT_ORIGIN}`,
      `frame-ancestors 'self' ${MEDVAULT_ORIGIN}`,
      "form-action 'self'",
      "base-uri 'self'",
    ].join('; '));
    ur.pipe(res);
  });
  up.on('error', () => {
    if (!res.headersSent) page(res, 502, 'MedVault service is not running. Please start it and try again.');
    else res.destroy();
  });
  req.pipe(up);
}

async function handler(req, res) {
  try {
    res.set('Content-Security-Policy', `default-src 'self'; frame-src 'self' ${MEDVAULT_ORIGIN}; frame-ancestors 'self' ${MEDVAULT_ORIGIN}`);
    res.removeHeader('X-Frame-Options');
    if (!SECRET) return page(res, 503, 'MedVault is not configured (MEDVAULT_SSO_SECRET missing).');
    const path = req.path;
    if (path === '/' || path === '') {
      const user = await S.authFromToken(req.cookies[S.COOKIE]);
      if (!user) return res.redirect('/login.html');
      return res.set('Cache-Control', 'no-store').redirect('/medvault/sso?t=' + encodeURIComponent(signToken(user)));
    }
    if (!PUBLIC_PREFIXES.some((p) => path === p || path.startsWith(p))) {
      const user = await S.authFromToken(req.cookies[S.COOKIE]);
      if (!user) return res.redirect('/medvault/');
    }
    proxy(req, res);
  } catch (err) {
    console.error('[medvault]', err);
    if (!res.headersSent) page(res, 500, 'Something went wrong.');
  }
}

module.exports = { handler, signToken };