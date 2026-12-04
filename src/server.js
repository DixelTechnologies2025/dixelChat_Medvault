const path = require('path');
const http = require('http');
const express = require('express');
const helmet = require('helmet');
const cookieParser = require('cookie-parser');
const cfg = require('./config');
const db = require('./db');
const S = require('./security');
const rt = require('./realtime');
const { smtpConfigured } = require('./mailer');
const { ensureAdminsInAllGroups } = require('./group-admins');

const app = express();
app.set('trust proxy', 1);
app.disable('x-powered-by');
if (cfg.trustProxy) app.set('trust proxy', 1);

app.use(helmet({
  contentSecurityPolicy: {
    useDefaults: true,
    directives: {
      'default-src': ["'self'"],
      'script-src': ["'self'"],
      'style-src': ["'self'"],
      'img-src': ["'self'", 'data:'],
      'connect-src': ["'self'"],
      'frame-src': ["'self'", 'https://medvault-sdh4.onrender.com'],
      'frame-ancestors': ["'none'"],
      'upgrade-insecure-requests': cfg.cookieSecure ? [] : null,
    },
  },
  hsts: cfg.cookieSecure,
}));
app.use(cookieParser());
// MedVault (integrated app): mounted before body parsing so large uploads stream straight through.
app.use('/medvault', require('./medvault').handler);
app.use(express.json({ limit: '20kb' }));

// ---- API ----
app.use('/api', S.requireCustomHeader);
app.use('/api/auth', require('./routes/auth'));
app.use('/api/admin', S.requireAuth, S.requireAdmin, require('./routes/admin'));
app.use('/api/admin/attendance', S.requireAuth, S.requireAdmin, require('./routes/admin-attendance'));
app.use('/api', S.requireAuth, require('./routes/attendance'));
app.use('/api', S.requireAuth, require('./routes/profile'));
app.use('/api', S.requireAuth, require('./routes/chat'));
app.use('/api', S.requireAuth, require('./routes/groups'));
app.use('/api', (req, res) => res.status(404).json({
  message: `API endpoint not found for ${req.method} ${req.baseUrl}${req.path}.`,
}));

// ---- Pages ----
const signedIn = (req) => S.authFromToken(req.cookies[S.COOKIE]);
app.get('/', async (req, res) => res.redirect((await signedIn(req)) ? '/chat' : '/login.html'));
app.get('/chat', async (req, res) => {
  if (!(await signedIn(req))) return res.redirect('/login.html');
  res.set('Cache-Control', 'no-store').sendFile(path.join(cfg.root, 'views', 'chat.html'));
});
app.get('/admin', async (req, res) => {
  const u = await signedIn(req);
  if (!u) return res.redirect('/login.html');
  if (u.role !== 'admin') return res.redirect('/chat');
  res.set('Cache-Control', 'no-store').sendFile(path.join(cfg.root, 'views', 'admin.html'));
});
app.use(express.static(path.join(cfg.root, 'public'), {
  index: false,
  dotfiles: 'ignore',
  setHeaders(res) {
    if (!cfg.isProd) res.setHeader('Cache-Control', 'no-store');
  },
}));

app.use((err, req, res, next) => {
  if (err.type === 'entity.parse.failed') return res.status(400).json({ message: 'Invalid request.' });
  console.error('[error]', err);
  res.status(500).json({ message: 'Something went wrong on the server.' });
});

const server = http.createServer(app);
rt.attach(server, cfg);

// ---- Housekeeping: expired sessions/tokens and message retention ----
async function housekeeping() {
  const now = Date.now();
  await db.prepare('DELETE FROM sessions WHERE expires_at < ?').run(now);
  await db.prepare('DELETE FROM tokens WHERE expires_at < ?').run(now - 7 * 864e5);
  if (cfg.retentionDays > 0) {
    const n = (await db.prepare('DELETE FROM messages WHERE created_at < ?').run(now - cfg.retentionDays * 864e5)).changes;
    if (n) console.log(`[retention] deleted ${n} message(s) older than ${cfg.retentionDays} days`);
  }
}

async function start() {
  await db.initialize();
  await db.seedAdmin();
  const repaired = await ensureAdminsInAllGroups();
  for (const { groupId } of repaired) {
    await rt.sendToGroupMembers(groupId, { type: 'group_member_added', groupId });
  }
  await housekeeping();
  const { n: admins } = await db.prepare("SELECT COUNT(*) n FROM users WHERE role='admin'").get();
  setInterval(() => {
    housekeeping().catch((err) => console.error('[housekeeping] Failed:', err));
  }, 3600 * 1000).unref();
  return new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(cfg.port, () => {
      server.removeListener('error', reject);
      console.log(`${cfg.companyName} chat running at ${cfg.appUrl} (port ${cfg.port})`);
      if (!smtpConfigured) console.log('[mail] SMTP not configured: password reset links print here and in data/dev-mail.log');
      if (!admins) console.log('[setup] No administrator yet. Set ADMIN_EMAIL and ADMIN_PASSWORD or run: npm run create-admin -- you@' + cfg.companyDomain + ' "Your Name"');
      resolve();
    });
  });
}

if (require.main === module) {
  start().catch((err) => {
    console.error('[setup] Failed to start server:', err);
    process.exitCode = 1;
  });
}
module.exports = { app, server, start };