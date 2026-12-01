import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, readdirSync, renameSync, rmSync, utimesSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import {
  assertApprovedScopeUnchanged,
  readApprovedScope,
  selectInstallationRepositories,
} from '../scripts/audit/codeql_installation_scope.mjs';

const approved = {
  version: 1,
  organization: 'example-audit',
  repositories: [{ id: 21, name: 'one' }, { id: 22, name: 'two' }, { id: 23, name: 'three' }],
};

function scopeFixture(t, content = JSON.stringify(approved)) {
  const directory = mkdtempSync(join(tmpdir(), 'codeql-scope-test-'));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  const path = join(directory, 'scope.json');
  writeFileSync(path, content);
  return { path, directory };
}

function installationRepo(repo, overrides) {
  return { ...repo, full_name: `${approved.organization}/${repo.name}`,
    archived: false, disabled: false, ...overrides };
}

test('reading and rechecking the approved document does not modify the directory', t => {
  const { path, directory } = scopeFixture(t);
  const snapshot = readApprovedScope(path);
  assert.deepEqual(snapshot.document, approved);
  assertApprovedScopeUnchanged(snapshot);
  assert.equal(readFileSync(path, 'utf8'), JSON.stringify(approved));
  assert.deepEqual(readdirSync(directory), ['scope.json']);
});

test('an unchanged payload with different metadata requires fresh approval', t => {
  const { path } = scopeFixture(t);
  const snapshot = readApprovedScope(path);
  utimesSync(path, 1, 1);
  assert.throws(() => assertApprovedScopeUnchanged(snapshot), /invalid_installation_scope/);
  assert.equal(readFileSync(path, 'utf8'), JSON.stringify(approved));
});

test('changing scope content invalidates its snapshot', t => {
  const { path } = scopeFixture(t);
  const snapshot = readApprovedScope(path);
  writeFileSync(path, JSON.stringify({ ...approved, organization: 'other-audits' }));
  assert.throws(() => assertApprovedScopeUnchanged(snapshot), /invalid_installation_scope/);
});

test('scope files must be regular files and fit within 64 KiB', t => {
  const exact = JSON.stringify(approved).padEnd(64 * 1024, ' ');
  const { path, directory } = scopeFixture(t, exact);
  assert.deepEqual(readApprovedScope(path).document, approved);
  assert.throws(() => readApprovedScope(directory), /invalid_installation_scope/);
  writeFileSync(path, exact + ' ');
  assert.throws(() => readApprovedScope(path), /invalid_installation_scope/);
});

test('ambiguous or unsupported approval documents are rejected', t => {
  const { path } = scopeFixture(t);
  for (const content of ['{', Buffer.from([0xff])]) {
    writeFileSync(path, content);
    assert.throws(() => readApprovedScope(path), { message: 'invalid_installation_scope' });
  }
  const [first, second] = approved.repositories;
  for (const document of [
    { ...approved, version: 2 },
    { ...approved, organization: 'Lrtch' },
    { ...approved, unexpected: true },
    { ...approved, repositories: [] },
    { ...approved, repositories: [first, first] },
    { ...approved, repositories: [first, { ...second, name: 'ONE' }] },
    { ...approved, repositories: [{ id: '21', name: 'one' }] },
  ]) {
    writeFileSync(path, JSON.stringify(document));
    assert.throws(() => readApprovedScope(path), /invalid_installation_scope/);
  }
});

test('malformed JSON is rejected before the scope token scan', t => {
  const truncated = '{"organization":"' + 'a'.repeat(60 * 1024);
  const valid = JSON.stringify(approved);
  const { path } = scopeFixture(t, truncated);
  const matchAll = String.prototype.matchAll;
  const scanned = [];
  t.mock.method(String.prototype, 'matchAll', function (pattern) {
    const text = String(this);
    if (text === truncated || text === valid) scanned.push(text);
    return matchAll.call(this, pattern);
  });
  assert.throws(() => readApprovedScope(path), { message: 'invalid_installation_scope' });
  assert.deepEqual(scanned, []);

  writeFileSync(path, valid);
  assert.deepEqual(readApprovedScope(path).document, approved);
  assert.deepEqual(scanned, [valid]);
});

test('duplicate JSON members are rejected, including escaped spellings', t => {
  const { path } = scopeFixture(t);
  const prefix = '{"version":1,"organization":"example-audit",';
  for (const body of [
    '"repositories":[{"id":99,"name":"other"}],"repositories":[{"id":21,"name":"one"}]}',
    '"repositories":[{"id":99,"\\u0069d":21,"name":"one"}]}',
  ]) {
    writeFileSync(path, prefix + body);
    assert.throws(() => readApprovedScope(path), { message: 'invalid_installation_scope' });
  }
  writeFileSync(path, '{\n "repositories": [{"name": "one", "i\\u0064": 21}],\n'
    + '"organization": "example-audit", "version": 1\n}');
  assert.deepEqual(readApprovedScope(path).document, { ...approved, repositories: [approved.repositories[0]] });
});

test('scope IDs and version require exact positive integer tokens', t => {
  const { path } = scopeFixture(t);
  const rawScope = (version, id) => '{"organization":"example-audit","version":' + version
    + ',"repositories":[{"name":"repo2e1","id":' + id + '}]}';
  for (const [version, id] of [
    ['1', '21.0000000000000001'],
    ['1.00000000000000001', '21'],
    ['1', '21.0'],
    ['1', '2.1e1'],
    ['1e0', '21'],
    ['1', '-21'],
    ['1', '0'],
    ['1', '9007199254740992'],
  ]) {
    writeFileSync(path, rawScope(version, id));
    assert.throws(() => readApprovedScope(path), { message: 'invalid_installation_scope' });
  }
  writeFileSync(path, rawScope('1', '9007199254740991'));
  const { document } = readApprovedScope(path);
  assert.equal(document.version, 1);
  assert.deepEqual(document.repositories, [{ id: Number.MAX_SAFE_INTEGER, name: 'repo2e1' }]);
});

test('all pages match before archived and disabled repositories are excluded', t => {
  const { path } = scopeFixture(t);
  const [first, second, third] = approved.repositories;
  const active = installationRepo(first, { full_name: 'Example-Audit/One' });
  const repositories = selectInstallationRepositories(readApprovedScope(path), [
    { total_count: 3, repositories: [installationRepo(third, { disabled: true }), active] },
    { total_count: 3, repositories: [installationRepo(second, { archived: true })] },
  ]);
  assert.deepEqual(repositories, [{ id: active.id, name: active.name, full_name: active.full_name }]);
});

test('selection refuses stale approval before inspecting installation pages', t => {
  const { path } = scopeFixture(t);
  const snapshot = readApprovedScope(path);
  const replacement = path + '.replacement';
  writeFileSync(replacement, JSON.stringify({ ...approved, organization: 'other-audits' }));
  renameSync(replacement, path);
  const pages = [{ get total_count() { assert.fail('inspected pages with stale approval'); } }];
  assert.throws(() => selectInstallationRepositories(snapshot, pages), { message: 'invalid_installation_scope' });
});

test('selection detects a real file replacement during page validation', t => {
  const { path } = scopeFixture(t);
  const snapshot = readApprovedScope(path);
  const [first, second, third] = approved.repositories.map(repo => installationRepo(repo));
  const replacement = path + '.replacement';
  writeFileSync(replacement, JSON.stringify({ ...approved, repositories: approved.repositories.slice(1) }));
  let replaced = false;
  Object.defineProperty(third, 'disabled', {
    get() {
      renameSync(replacement, path);
      replaced = true;
      return false;
    },
  });
  const pages = [{ total_count: 3, repositories: [first, second, third] }];
  assert.throws(() => selectInstallationRepositories(snapshot, pages), { message: 'invalid_installation_scope' });
  assert.equal(replaced, true);
  assert.deepEqual(readApprovedScope(path).document.repositories, approved.repositories.slice(1));
});

test('selection requires a snapshot issued by the scope reader', t => {
  const { path } = scopeFixture(t);
  const snapshot = readApprovedScope(path);
  const other = { ...approved, repositories: [{ id: 99, name: 'other' }] };
  const pages = [{ total_count: 1, repositories: [installationRepo(other.repositories[0])] }];
  assert.throws(
    () => selectInstallationRepositories({ ...snapshot, document: other }, pages),
    { message: 'invalid_installation_scope' },
  );
});

test('non-ASCII spellings are rejected before case-insensitive comparison', t => {
  const document = { version: 1, organization: 'key-audit', repositories: [{ id: 21, name: 'kit' }] };
  const { path } = scopeFixture(t, JSON.stringify(document));
  const snapshot = readApprovedScope(path);
  const valid = { ...document.repositories[0], full_name: 'Key-Audit/Kit', archived: false, disabled: false };
  const page = repo => [{ total_count: 1, repositories: [repo] }];
  assert.deepEqual(selectInstallationRepositories(snapshot, page(valid)), [
    { id: valid.id, name: valid.name, full_name: valid.full_name },
  ]);
  for (const override of [
    { name: '\u212ait' },
    { full_name: 'Key-Audit/\u212ait' },
    { full_name: '\u212aey-Audit/Kit' },
  ]) {
    assert.throws(
      () => selectInstallationRepositories(snapshot, page({ ...valid, ...override })),
      { message: 'installation_scope_mismatch' },
    );
  }
});

test('missing, duplicate, foreign and malformed installation records fail closed', t => {
  const { path } = scopeFixture(t);
  const snapshot = readApprovedScope(path);
  const [first, second, third] = approved.repositories.map(repo => installationRepo(repo));
  const page = repositories => ({ total_count: 3, repositories });
  for (const pages of [
    [],
    [page([first, second])],
    [page([first, second]), page([first])],
    [page([first, second, { ...third, id: 900 }])],
    [page([first, second, { ...third, full_name: 'foreign/three' }])],
    [page([first, second, { ...third, archived: 'false' }])],
    [page([first, second, third]), { total_count: 2, repositories: [] }],
  ]) {
    assert.throws(() => selectInstallationRepositories(snapshot, pages), /installation_scope_mismatch/);
  }
});
