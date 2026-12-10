const crypto = require('crypto');
const fs = require('fs');
const path = require('path');

function setSecret(envPath, secret) {
  const contents = fs.existsSync(envPath) ? fs.readFileSync(envPath, 'utf8') : '';
  const setting = `MEDVAULT_SSO_SECRET=${secret}`;
  const pattern = /(^|\r?\n)[ \t]*MEDVAULT_SSO_SECRET[ \t]*=[^\r\n]*/g;
  const updated = /^[ \t]*MEDVAULT_SSO_SECRET[ \t]*=/m.test(contents)
    ? contents.replace(pattern, (_, prefix) => `${prefix}${setting}`)
    : `${contents}${contents && !contents.endsWith('\n') ? '\n' : ''}${setting}\n`;
  fs.writeFileSync(envPath, updated, { mode: 0o600 });
}

function configure(root = path.join(__dirname, '..')) {
  const secret = crypto.randomBytes(32).toString('base64url');
  setSecret(path.join(root, '.env'), secret);
  setSecret(path.join(root, 'medvault', '.env'), secret);
  return secret;
}

if (require.main === module) {
  try {
    configure();
    console.log('MedVault SSO configured for local development in .env and medvault/.env.');
    console.log('For deployed services, set the same MEDVAULT_SSO_SECRET on both services.');
  } catch (error) {
    console.error('Unable to configure MedVault SSO:', error.message);
    process.exitCode = 1;
  }
}

module.exports = { configure };
