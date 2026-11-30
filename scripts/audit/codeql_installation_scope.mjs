import { createHash } from 'node:crypto';
import { closeSync, constants, fstatSync, openSync, readSync, statSync } from 'node:fs';
import { isAbsolute, sep } from 'node:path';

const MAX_SCOPE_BYTES = 64 * 1024;
const ORGANIZATION_NAME = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$/;
const REPOSITORY_NAME = /^[A-Za-z0-9_.-]{1,100}$/;

function revision(stat) {
  return [stat.dev, stat.ino, stat.size, stat.mtimeNs, stat.ctimeNs];
}

function sameRevision(expected, actual) {
  return expected.every((value, index) => value === actual[index]);
}

function readSnapshot(path) {
  const before = statSync(path, { bigint: true });
  if (!before.isFile() || before.size > BigInt(MAX_SCOPE_BYTES)) {
    throw new Error('invalid_installation_scope');
  }
  const expected = revision(before);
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
    if (length > MAX_SCOPE_BYTES || BigInt(length) !== opened.size
        || !sameRevision(expected, revision(fstatSync(fd, { bigint: true })))
        || !sameRevision(expected, revision(statSync(path, { bigint: true })))) {
      throw new Error('invalid_installation_scope');
    }

    const bytes = buffer.subarray(0, length);
    return { bytes, revision: expected, digest: createHash('sha256').update(bytes).digest('hex') };
  } finally {
    closeSync(fd);
  }
}

function parseScope(bytes) {
  let document;
  try {
    document = JSON.parse(new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes));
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
  return Object.freeze({
    path: absolutePath,
    document: parseScope(snapshot.bytes),
    revision: Object.freeze(snapshot.revision),
    digest: snapshot.digest,
  });
}

/** Throw if the approved file no longer has the snapshot's revision and content. */
export function assertApprovedScopeUnchanged(snapshot) {
  const current = readSnapshot(snapshot.path);
  if (!sameRevision(snapshot.revision, current.revision) || snapshot.digest !== current.digest) {
    throw new Error('invalid_installation_scope');
  }
}

/** Check all pages from one installation and return the active repositories. */
export function selectInstallationRepositories(snapshot, pages) {
  const { organization, repositories } = snapshot.document;
  const remaining = new Map(repositories.map(repo => [repo.id, repo.name.toLowerCase()]));
  const active = [];
  if (!Array.isArray(pages) || pages.length === 0) throw new Error('installation_scope_mismatch');

  for (const page of pages) {
    if (!page || page.total_count !== repositories.length || !Array.isArray(page.repositories)
        || page.repositories.length === 0) {
      throw new Error('installation_scope_mismatch');
    }
    for (const repo of page.repositories) {
      if (!repo || typeof repo.name !== 'string' || typeof repo.full_name !== 'string'
          || remaining.get(repo.id) !== repo.name.toLowerCase()
          || repo.full_name.toLowerCase() !== `${organization}/${repo.name}`.toLowerCase()
          || typeof repo.archived !== 'boolean' || typeof repo.disabled !== 'boolean') {
        throw new Error('installation_scope_mismatch');
      }
      remaining.delete(repo.id);
      if (!repo.archived && !repo.disabled) active.push({ id: repo.id, name: repo.name, full_name: repo.full_name });
    }
  }
  if (remaining.size !== 0) throw new Error('installation_scope_mismatch');
  return active;
}
