import { createHash } from 'node:crypto';
import { closeSync, constants, fstatSync, openSync, readSync, statSync } from 'node:fs';
import { isAbsolute, sep } from 'node:path';

const MAX_SCOPE_BYTES = 64 * 1024;
const ORGANIZATION_NAME = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$/;
const REPOSITORY_NAME = /^[A-Za-z0-9_.-]{1,100}$/;
const approvedSnapshots = new WeakSet();

function revision(stat) {
  return [stat.dev, stat.ino, stat.size, stat.mtimeNs, stat.ctimeNs];
}

function sameRevision(expected, actual) {
  return expected.every((value, index) => value === actual[index]);
}

function readSnapshot(path, approved) {
  const before = statSync(path, { bigint: true });
  if (!before.isFile() || before.size > BigInt(MAX_SCOPE_BYTES)) {
    throw new Error('invalid_installation_scope');
  }
  const expected = revision(before);
  if (approved && !sameRevision(approved.revision, expected)) {
    throw new Error('invalid_installation_scope');
  }
  const fd = openSync(path, constants.O_RDONLY | constants.O_NONBLOCK);
  try {
    const opened = fstatSync(fd, { bigint: true });
    if (!opened.isFile() || !sameRevision(expected, revision(opened))) {
      throw new Error('invalid_installation_scope');
    }

    const buffer = Buffer.alloc(MAX_SCOPE_BYTES + 1);
    let length = 0;
    while (length < buffer.length) {
      const read = readSync(fd, buffer, length, buffer.length - length, null);
      if (read === 0) break;
      length += read;
    }
    if (length > MAX_SCOPE_BYTES || BigInt(length) !== opened.size) {
      throw new Error('invalid_installation_scope');
    }

    const bytes = buffer.subarray(0, length);
    const digest = createHash('sha256').update(bytes).digest('hex');
    if ((approved && approved.digest !== digest)
        || !sameRevision(expected, revision(fstatSync(fd, { bigint: true })))
        || !sameRevision(expected, revision(statSync(path, { bigint: true })))) {
      throw new Error('invalid_installation_scope');
    }
    return { bytes, revision: expected, digest };
  } finally {
    closeSync(fd);
  }
}

function validateScopeTokens(text) {
  // Inspect the original tokens for duplicate keys and rounded numbers after
  // JSON.parse has checked the grammar. Consume entire strings, including escapes.
  const tokens = /("(?:[^"\\]|\\.)*")([ \t\r\n]*:)?|(-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)|[{}]/g;
  const objects = [];
  for (const [token, string, colon, number] of text.matchAll(tokens)) {
    if (token === '{') {
      objects.push(new Set());
    } else if (token === '}') {
      objects.pop();
    } else if (colon) {
      const members = objects.at(-1);
      const name = JSON.parse(string);
      if (!members || members.has(name)) throw new Error('invalid_installation_scope');
      members.add(name);
    } else if (number !== undefined && !/^(?:0|[1-9][0-9]*)$/.test(number)) {
      throw new Error('invalid_installation_scope');
    }
  }
}

function parseScope(bytes) {
  let document;
  try {
    const text = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes);
    document = JSON.parse(text);
    validateScopeTokens(text);
  } catch {
    throw new Error('invalid_installation_scope');
  }
  if (!document || typeof document !== 'object' || Array.isArray(document)
      || Object.keys(document).sort().join(',') !== 'organization,repositories,version'
      || document.version !== 1 || typeof document.organization !== 'string'
      || !ORGANIZATION_NAME.test(document.organization) || document.organization.toLowerCase() === 'lrtch'
      || !Array.isArray(document.repositories) || document.repositories.length < 1
      || document.repositories.length > 500) {
    throw new Error('invalid_installation_scope');
  }

  const ids = new Set(), names = new Set();
  for (const repo of document.repositories) {
    if (!repo || typeof repo !== 'object' || Array.isArray(repo)
        || Object.keys(repo).sort().join(',') !== 'id,name'
        || !Number.isSafeInteger(repo.id) || repo.id <= 0
        || typeof repo.name !== 'string' || !REPOSITORY_NAME.test(repo.name)
        || ids.has(repo.id) || names.has(repo.name.toLowerCase())) {
      throw new Error('invalid_installation_scope');
    }
    ids.add(repo.id);
    names.add(repo.name.toLowerCase());
    Object.freeze(repo);
  }
  Object.freeze(document.repositories);
  return Object.freeze(document);
}

/** Read the scope file once and retain the revision of the bytes that were parsed. */
export function readApprovedScope(path) {
  // Keep the filesystem's order of path resolution, including links and '..'.
  const absolutePath = isAbsolute(path) ? path : process.cwd() + sep + path;
  const snapshot = readSnapshot(absolutePath);
  const approved = Object.freeze({
    path: absolutePath,
    document: parseScope(snapshot.bytes),
    revision: Object.freeze(snapshot.revision),
    digest: snapshot.digest,
  });
  approvedSnapshots.add(approved);
  return approved;
}

function readVerifiedScope(snapshot) {
  if (!approvedSnapshots.has(snapshot)) throw new Error('invalid_installation_scope');
  return readSnapshot(snapshot.path, snapshot).bytes;
}

/** Throw if the approved file no longer has the snapshot's revision and content. */
export function assertApprovedScopeUnchanged(snapshot) {
  readVerifiedScope(snapshot);
}

/**
 * Validate installation pages against freshly read approved bytes. Reopen the
 * file after validation to check the revision and digest a second time.
 * The result is a snapshot at that final check. Callers must revalidate before
 * later use if the approval file can change in the meantime.
 */
export function selectInstallationRepositories(snapshot, pages) {
  const { organization, repositories } = parseScope(readVerifiedScope(snapshot));
  const remaining = new Map(repositories.map(repo => [repo.id, repo.name.toLowerCase()]));
  const active = [];
  if (!Array.isArray(pages) || pages.length === 0) throw new Error('installation_scope_mismatch');

  for (const page of pages) {
    if (!page || page.total_count !== repositories.length || !Array.isArray(page.repositories)
        || page.repositories.length === 0) {
      throw new Error('installation_scope_mismatch');
    }
    for (const repo of page.repositories) {
      if (!repo) throw new Error('installation_scope_mismatch');
      const { id, name, full_name, archived, disabled } = repo;
      if (typeof name !== 'string' || !REPOSITORY_NAME.test(name) || typeof full_name !== 'string'
          || typeof archived !== 'boolean' || typeof disabled !== 'boolean') {
        throw new Error('installation_scope_mismatch');
      }
      const parts = full_name.split('/');
      const [ownerName, repoName] = parts;
      if (parts.length !== 2 || !ORGANIZATION_NAME.test(ownerName) || !REPOSITORY_NAME.test(repoName)
          || remaining.get(id) !== name.toLowerCase() || repoName.toLowerCase() !== name.toLowerCase()
          || ownerName.toLowerCase() !== organization.toLowerCase()) {
        throw new Error('installation_scope_mismatch');
      }
      remaining.delete(id);
      if (!archived && !disabled) active.push({ id, name, full_name });
    }
  }
  if (remaining.size !== 0) throw new Error('installation_scope_mismatch');
  assertApprovedScopeUnchanged(snapshot);
  return active;
}
