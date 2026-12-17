// Only the host has the private key. Node's crypto primitives work with the stock host Python.
import { createDecipheriv, createHash, createPrivateKey, createPublicKey,
  diffieHellman, generateKeyPairSync } from 'node:crypto';
import { closeSync, constants, fstatSync, fsyncSync, lstatSync, mkdirSync,
  openSync, readFileSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';

function check(value) {
  if (!value) throw new Error();
}

function keyPair(create) {
  const dir = join(homedir(), '.config', 'binance-portfolio');
  if (create) mkdirSync(dir, { mode: 0o700, recursive: true });
  const info = lstatSync(dir);
  check(info.isDirectory() && info.uid === process.getuid() && (info.mode & 0o077) === 0);
  const path = join(dir, 'receiver.pk8');
  if (create) {
    let fd;
    try {
      fd = openSync(path, 'wx', 0o600);
      const key = generateKeyPairSync('x25519').privateKey;
      writeFileSync(fd, key.export({ type: 'pkcs8', format: 'der' }));
      fsyncSync(fd);
    } catch (e) {
      if (e.code !== 'EEXIST') throw e;
    } finally { if (fd !== undefined) closeSync(fd); }
  }
  const fd = openSync(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const stat = fstatSync(fd);
    check(stat.isFile() && stat.nlink === 1 && stat.uid === process.getuid() &&
      (stat.mode & 0o077) === 0 && stat.size < 256);
    const privateKey = createPrivateKey({ key: readFileSync(fd), type: 'pkcs8', format: 'der' });
    check(privateKey.asymmetricKeyType === 'x25519');
    const pub = createPublicKey(privateKey).export({ format: 'jwk' }).x;
    const kid = createHash('sha256').update(Buffer.from(pub, 'base64url')).digest('hex');
    return { privateKey, kid, address: 'bp1.' + pub + '.' + kid.slice(0, 8) };
  } finally { closeSync(fd); }
}

function decode(segment) {
  const bytes = Buffer.from(segment, 'base64url');
  check(bytes.length > 0 && bytes.toString('base64url') === segment);
  return bytes;
}

function open(token, keys) {
  const parts = token.split('.');
  check(parts.length === 5 && !parts[1] && parts[0].length < 1024);
  const header = JSON.parse(decode(parts[0]).toString('utf8'));
  const epk = header.epk;
  check(Object.keys(header).sort().join() === 'alg,enc,epk,kid' &&
    header.alg === 'ECDH-ES' && header.enc === 'A256GCM' && header.kid === keys.kid &&
    Object.keys(epk).sort().join() === 'crv,kty,x' && epk.kty === 'OKP' &&
    epk.crv === 'X25519' && decode(epk.x).length === 32);
  const iv = decode(parts[2]);
  const tag = decode(parts[4]);
  check(iv.length === 12 && tag.length === 16);
  const pub = createPublicKey({ key: epk, format: 'jwk' });
  const secret = diffieHellman({ privateKey: keys.privateKey, publicKey: pub });
  const key = createHash('sha256').update(Buffer.from([0, 0, 0, 1])).update(secret)
    .update(Buffer.from([0, 0, 0, 7])).update('A256GCM')
    .update(Buffer.from([0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 0])).digest();
  secret.fill(0);
  const decipher = createDecipheriv('aes-256-gcm', key, iv);
  key.fill(0);
  decipher.setAAD(Buffer.from(parts[0]));
  decipher.setAuthTag(tag);
  return Buffer.concat([decipher.update(decode(parts[3])), decipher.final()]);
}

try {
  const mode = process.argv[2];
  if (mode === '--recipient') {
    console.log(keyPair(true).address);
  } else {
    check(mode === '--open' && !process.stdout.isTTY);
    const raw = readFileSync(0);
    check(raw.length <= 700 * 1024);
    process.stdout.write(open(raw.toString('utf8'), keyPair(false)));
  }
} catch {
  console.error('Check the private receiver on this Mac and the original encrypted artifact.');
  process.exitCode = 1;
}
