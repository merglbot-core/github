import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, readdirSync, rmSync, utimesSync, writeFileSync } from 'node:fs';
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
