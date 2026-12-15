#!/usr/bin/env node
// codeql-conflict-scan — daily, estate-wide, fail-closed.
//
// Detects the class github#789 documented: a repo with GitHub CodeQL DEFAULT SETUP
// `configured` that ALSO carries an advanced CodeQL workflow. GitHub rejects the
// advanced SARIF ("CodeQL analyses from advanced configurations cannot be processed
// when the default setup is enabled"), so the advanced languages silently stop being
// scanned while the default setup's own `Analyze (...)` check stays green.
//
// Why a separate daily tool: the one-shot `fix-codeql-conflict.sh` hardcoded 4 of 14
// orgs and nothing watched continuously — the only conflict in the estate sat for
// three weeks in an org the sweep never reached. The scheduled mode discovers
// orgs through `user/orgs`; an opt-in App canary uses an exact approved scope.
//
// Output: ~/.merglbot/codeql-conflict/latest.json (+ history jsonl). Exit codes:
//   0 = swept, no conflict     2 = conflict(s) found     1 = scan, report publication or output delivery incomplete
// Publication appends one durable history line first, then atomically replaces latest.json
// (temporary file, fsync, rename, directory fsync). A reader sees either the complete previous
// or the complete new latest.json, never a partial one. An interrupted append leaves at most one
// incomplete history line, which the next run terminates and readers skip.
// Threat model: one writer per output directory (the launchd job runs one instance; the
// installation canary is a separate isolated directory). The output directory must be owned by
// this user and not writable by others, and no ancestor may be writable by another user unless
// it is sticky, so only this user or root could redirect a path during publication; the pinned
// directory checks below detect such a redirect but do not claim to exclude it.
// A partial sweep is reported as status=DEGRADED with the unswept repos named; it is
// NOT a clean zero. The autonomy digest renders this file and flags staleness.
//
// Usage: node codeql-conflict-scan.mjs [--json] [--org <login>]... [--quiet]
// Installation canary: --installation-scope <approved.json> --output-dir <isolated-dir>

import { execFileSync } from 'node:child_process';
import { mkdirSync, readFileSync, mkdtempSync, chmodSync, rmSync, existsSync, lstatSync,
  realpathSync, fstatSync, writeSync, openSync, closeSync, fsyncSync, renameSync, unlinkSync,
  readSync, readdirSync, statSync, accessSync, constants as fsConstants } from 'node:fs';
import { randomBytes } from 'node:crypto';
import { homedir, tmpdir } from 'node:os';
import { join, resolve, dirname, basename } from 'node:path';

// A reader may stop consuming either stream. The collector still records its own verdict.
function handleStreamError(error) {
  if (error.code !== 'EPIPE') throw error;
}
// The stdout write callback reports delivery errors to the exit-status logic.
process.stdout.on('error', () => {});
process.stderr.on('error', handleStreamError);

// Filenames from github#789's estate sweep + a content probe for anything else that
// calls the CodeQL analyze action under a different name.
const ADVANCED_NAMES = /^(codeql(-analysis)?|security-codeql)\.ya?ml$/i;
const ANALYZE_ACTION = /^github\/codeql-action\/analyze@/i;
const INIT_ACTION = /^github\/codeql-action\/init@/i;
const REPOSITORY_NAME = /^[A-Za-z0-9_.-]{1,100}$/;

const args = process.argv.slice(2);
const wantJson = args.includes('--json');
const quiet = args.includes('--quiet');
const onlyOrgs = [];
let scopeFile, isolatedOutput;
for (let i = 0; i < args.length; i++) {
  const arg = args[i];
  if (arg === '--json' || arg === '--quiet') continue;
  if (!['--org', '--installation-scope', '--output-dir'].includes(arg)
      || !args[i + 1] || args[i + 1].startsWith('--')) {
    throw new Error('invalid_arguments');
  }
  const value = args[++i];
  if (arg === '--org') onlyOrgs.push(value.toLowerCase());
  if (arg === '--installation-scope') {
    if (scopeFile) throw new Error('invalid_arguments');
    scopeFile = value;
  }
  if (arg === '--output-dir') {
    if (isolatedOutput) throw new Error('invalid_arguments');
    isolatedOutput = value;
  }
}
if (Boolean(scopeFile) !== Boolean(isolatedOutput) || scopeFile && onlyOrgs.length) {
  throw new Error('invalid_arguments');
}
const SCHEDULED_DIR = join(homedir(), '.merglbot', 'codeql-conflict');
const OUT_DIR = isolatedOutput ? resolve(isolatedOutput) : SCHEDULED_DIR;
function canonicalDestination(path) {
  const missing = [];
  let cursor = path;
  while (!existsSync(cursor)) {
    missing.unshift(basename(cursor));
    const parent = dirname(cursor);
    if (parent === cursor) throw new Error('invalid_output_path');
    cursor = parent;
  }
  return resolve(realpathSync(cursor), ...missing);
}
function validateOutputIsolation(directory = OUT_DIR) {
  if (!isolatedOutput) return;
  if (canonicalDestination(directory) === canonicalDestination(SCHEDULED_DIR)) {
    throw new Error('output_must_be_isolated');
  }
  const scope = statSync(scopeFile);
  for (const path of [join(directory, 'latest.json'), join(directory, 'history.jsonl')]) {
    if (canonicalDestination(path) === canonicalDestination(resolve(scopeFile))) {
      throw new Error('output_aliases_installation_scope');
    }
    try {
      const entry = lstatSync(path);
      if (entry.isSymbolicLink()) throw new Error('output_file_symlink_denied');
      if (entry.dev === scope.dev && entry.ino === scope.ino) throw new Error('output_aliases_installation_scope');
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
    }
  }
}
validateOutputIsolation();
const isolatedGhConfig = scopeFile ? mkdtempSync(join(tmpdir(), 'merglbot-codeql-gh-')) : null;
if (isolatedGhConfig) {
  chmodSync(isolatedGhConfig, 0o700);
  process.on('exit', () => rmSync(isolatedGhConfig, { recursive: true, force: true }));
}

function readInstallationScope(file) {
  const raw = readFileSync(file);
  if (raw.length > 65536) throw new Error('invalid_installation_scope');
  const scope = JSON.parse(raw);
  if (!scope || typeof scope !== 'object' || Array.isArray(scope)
      || Object.keys(scope).sort().join(',') !== 'organization,repositories,version'
      || scope.version !== 1 || typeof scope.organization !== 'string'
      || !/^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$/.test(scope.organization)
      || scope.organization.toLowerCase() === 'lrtch'
      || !Array.isArray(scope.repositories) || !scope.repositories.length
      || scope.repositories.length > 500) throw new Error('invalid_installation_scope');
  const ids = new Set(), names = new Set();
  for (const repo of scope.repositories) {
    if (!repo || typeof repo !== 'object' || Array.isArray(repo)
        || Object.keys(repo).sort().join(',') !== 'id,name'
        || !Number.isSafeInteger(repo.id) || repo.id <= 0
        || typeof repo.name !== 'string' || !REPOSITORY_NAME.test(repo.name)
        || ids.has(repo.id) || names.has(repo.name.toLowerCase())) {
      throw new Error('invalid_installation_scope');
    }
    ids.add(repo.id); names.add(repo.name.toLowerCase());
  }
  return scope;
}

function installationRepositories(scope) {
  // This endpoint is installation-token-only. Never let gh fall back to its
  // personal keyring when running a canary with a missing explicit token.
  if (!process.env.GH_TOKEN || process.env.GH_HOST && process.env.GH_HOST !== 'github.com') {
    throw new Error('installation_identity_required');
  }
  const pages = JSON.parse(gh(['api', 'installation/repositories?per_page=100', '--paginate', '--slurp']));
  if (!Array.isArray(pages) || !pages.length) throw new Error('invalid_installation_scope');
  const actual = [];
  for (const page of pages) {
    if (!page || !Number.isSafeInteger(page.total_count)
        || page.total_count !== scope.repositories.length
        || !Array.isArray(page.repositories) || !page.repositories.length) {
      throw new Error('installation_scope_mismatch');
    }
    actual.push(...page.repositories);
  }
  const expected = new Map(scope.repositories.map(repo => [repo.id, repo.name.toLowerCase()]));
  const seen = new Set();
  if (actual.length !== expected.size) throw new Error('installation_scope_mismatch');
  for (const repo of actual) {
    if (!repo || !Number.isSafeInteger(repo.id) || seen.has(repo.id)
        || typeof repo.name !== 'string' || typeof repo.full_name !== 'string'
        || repo.full_name.toLowerCase() !== `${scope.organization}/${repo.name}`.toLowerCase()
        || expected.get(repo.id) !== repo.name.toLowerCase()
        || typeof repo.archived !== 'boolean' || typeof repo.disabled !== 'boolean') {
      throw new Error('installation_scope_mismatch');
    }
    seen.add(repo.id);
  }
  if (seen.size !== expected.size) throw new Error('installation_scope_mismatch');
  return actual.filter(repo => !repo.archived && !repo.disabled);
}

function sleepMs(ms) { Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms); }
// One retry on anything that is not a definitive 4xx: the first full sweep lost 8 workflow
// reads and 1 repo to transient failures inside a ~600-call burst (secondary rate limit).
// retry404: the contents API has answered 404 for a file the directory listing returned a
// second earlier (project-management-app/ci.yml, 2026-09-04) — for raw reads a 404 is retried.
function gh(ghArgs, { retry404 = false } = {}) {
  // The canary must not silently pick up a saved personal gh login when an
  // installation lease expires or the environment changes between calls.
  const childEnv = scopeFile ? {
    ...process.env,
    GH_CONFIG_DIR: isolatedGhConfig,
    GITHUB_TOKEN: '', GH_ENTERPRISE_TOKEN: '', GH_PROMPT_DISABLED: '1',
  } : process.env;
  let lastErr;
  for (let attempt = 0; attempt < 3; attempt++) {
    try {
      return execFileSync('gh', ghArgs, { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'],
        env: childEnv, maxBuffer: 64 * 1024 * 1024 });
    } catch (e) {
      lastErr = e;
      const msg = String(e.stderr || e.message || '');
      const definitive = retry404 ? /HTTP 403/ : /HTTP 40[34]/;
      if (definitive.test(msg) && !/rate limit|abuse|secondary/i.test(msg)) throw e;
      sleepMs(3000 * (attempt + 1));
    }
  }
  throw lastErr;
}
function workflowStructure(body) {
  // Psych projects parsed YAML; comments cannot masquerade as steps.
  // Keep the parser's environment and output bounded and never pass it the token.
  const parsed = execFileSync('ruby', [new URL('./codeql_workflow_probe.rb', import.meta.url).pathname], {
    input: body, encoding: 'utf8', timeout: 5000, maxBuffer: 1024 * 1024,
    env: { PATH: process.env.PATH || '/usr/bin:/bin' },
    stdio: ['pipe', 'pipe', 'pipe'],
  });
  return JSON.parse(parsed);
}
function workflowBody(repo, file, ref) {
  const path = `repos/${repo}/contents/.github/workflows/${file}${ref ? `?ref=${encodeURIComponent(ref)}` : ''}`;
  return gh(['api', path, '-H', 'Accept: application/vnd.github.raw'], { retry404: true });
}
function reusableTarget(uses, repo, ref) {
  const local = /^\.\/\.github\/workflows\/([A-Za-z0-9_.-]+\.ya?ml)$/.exec(uses);
  if (local && !local[1].includes('..')) return { repo, file: local[1], ref };
  const remote = /^([A-Za-z0-9_.-]+)\/([A-Za-z0-9_.-]+)\/\.github\/workflows\/([A-Za-z0-9_.-]+\.ya?ml)@([A-Za-z0-9._/-]+)$/.exec(uses);
  if (remote && !remote[3].includes('..') && !remote[4].includes('..')) {
    return { repo: `${remote[1]}/${remote[2]}`, file: remote[3], ref: remote[4] };
  }
  throw new Error('unresolved_reusable_workflow');
}
function invokesCodeql(body, repo, ref = null, visited = new Set(), depth = 0) {
  if (depth > 4) return { found: false, unknown: true };
  const shape = workflowStructure(body);
  // Local composite actions can hide CodeQL steps. Until their action.yml is
  // inspected, a clean answer is not justified for this repository.
  let unknown = shape.step_uses.some(uses => uses.startsWith('./'));
  let found = shape.step_uses.some(uses => ANALYZE_ACTION.test(uses));
  if (!found && shape.step_uses.some(uses => INIT_ACTION.test(uses))) unknown = true;
  if (scopeFile && shape.job_uses.length > 0) return { found, unknown: true };
  for (const uses of shape.job_uses) {
    let key, added = false;
    try {
      const target = reusableTarget(uses, repo, ref);
      key = `${target.repo}/${target.file}@${target.ref || 'default'}`;
      if (visited.has(key)) throw new Error('reusable_workflow_cycle');
      visited.add(key);
      added = true;
      const nested = workflowBody(target.repo, target.file, target.ref);
      const result = invokesCodeql(nested, target.repo, target.ref, visited, depth + 1);
      found ||= result.found;
      unknown ||= result.unknown;
    } catch {
      unknown = true;
    } finally {
      if (added) visited.delete(key);
    }
  }
  return { found, unknown };
}
function ghJson(path, { paginate = false } = {}) {
  const a = ['api', path];
  if (paginate) a.push('--paginate', '--slurp');
  const out = gh(a);
  const parsed = JSON.parse(out);
  if (paginate) return parsed.flat();
  return parsed;
}
function log(msg) { if (!quiet) process.stderr.write(msg + '\n'); }
function safeFailure(error) {
  if (!scopeFile) return String(error.stderr || error.message || error).split('\n')[0];
  const detail = String(error.stderr || error.message || error);
  if (/HTTP 404/.test(detail)) return 'not_found';
  if (/HTTP 40[13]/.test(detail)) return 'auth_or_scope_denied';
  if (/rate limit|secondary|abuse|HTTP 429/i.test(detail)) return 'rate_limited';
  if (/timed? out/i.test(detail)) return 'timeout';
  return 'github_call_failed';
}

const startedAt = new Date().toISOString();
const report = {
  at: startedAt,
  status: 'OK',
  orgs: {},
  repos_active: 0,
  repos_swept: 0,
  default_setup_configured: 0,
  advanced_workflow: 0,
  conflicts: [],
  unswept: [],
  // Repos where this identity cannot READ the code-scanning config (403 "not authorized") —
  // a repo we cannot read is one we could not have mis-configured either; listed, not red.
  unreadable: [],
  errors: [],
};

// Drop each scope only when the caller finishes its iteration normally.
// An exception in a repository leaves its name and the rest of the inventory available to the report.
const pendingScopes = new Map();
function* trackCoverage(items, scopeName, orgRow = null) {
  for (const item of items) pendingScopes.set(scopeName(item), orgRow);
  for (const item of items) {
    yield item;
    pendingScopes.delete(scopeName(item));
  }
}

function collect() {
  let orgs, scopedRepositories;
  if (scopeFile) {
    try {
      const scope = readInstallationScope(scopeFile);
      scopedRepositories = installationRepositories(scope);
      orgs = [scope.organization];
    } catch (error) {
      report.status = 'ERROR';
      report.errors.push(error?.message === 'installation_scope_mismatch'
        ? 'installation_scope_mismatch' : 'installation_scope_unavailable');
      return 1;
    }
  } else {
    try {
      const discovered = ghJson('user/orgs', { paginate: true });
      orgs = discovered.map(org => org?.login).filter(login => typeof login === 'string' && login.trim());
      if (orgs.length !== discovered.length) {
        report.unswept.push('unknown organization');
        report.errors.push('organization discovery contained an invalid login');
      }
      if (!orgs.length) throw new Error('user/orgs returned an empty list');
    } catch (e) {
      report.status = 'ERROR';
      report.errors.push(`org discovery failed: ${String(e.message || e).split('\n')[0]}`);
      return 1;
    }
    if (onlyOrgs.length) orgs = orgs.filter(o => onlyOrgs.includes(o.toLowerCase()));
  }

  for (const org of trackCoverage(orgs, name => `${name}/*`)) {
    let repos;
    try {
      repos = scopedRepositories ?? ghJson(`orgs/${org}/repos?per_page=100&type=all`, { paginate: true })
        .filter(r => !r?.archived && !r?.disabled);
    } catch (e) {
      report.orgs[org] = { repos: null, error: safeFailure(e) };
      report.unswept.push(`${org}/*`);
      continue;
    }
    const orgRow = { repos: 0, default_setup: 0, advanced: 0, conflicts: 0, unswept: 0 };
    report.orgs[org] = orgRow;
    const names = new Map();
    const prefix = org.toLowerCase() + '/';
    for (const [index, repo] of repos.entries()) {
      const full = repo?.full_name;
      if (typeof full === 'string' && full.toLowerCase().startsWith(prefix) &&
          REPOSITORY_NAME.test(full.slice(prefix.length))) {
        const key = full.toLowerCase();
        if (!names.has(key)) names.set(key, full);
      } else {
        const entry = `${org}/[unidentified entry ${index + 1}]`;
        report.unswept.push(entry);
        report.errors.push(`${entry}: repository name unavailable`);
        orgRow.unswept++;
      }
    }
    orgRow.repos = names.size + orgRow.unswept;
    report.repos_active += orgRow.repos;
    pendingScopes.delete(`${org}/*`);
    for (const full of trackCoverage([...names.values()], name => name, orgRow)) {
      let setup = null;
      try {
        setup = ghJson(`repos/${full}/code-scanning/default-setup`);
      } catch (e) {
        const msg = String(e.stderr || e.message || e);
        if (scopeFile && /HTTP 40[34]/.test(msg)) {
          // A scoped token can see repository metadata while lacking this
          // operation's permission. The 404/403 is ambiguous, not a clean no-op.
          if (/not authorized to read code scanning/i.test(msg)) report.unreadable.push(full);
          orgRow.unswept++; report.unswept.push(full);
          report.errors.push(`${full}: default-setup unverified`);
          continue;
        }
        // 404 = code scanning not available; 403 "Code Security must be enabled" = no code scanning
        // at all on this repo. Neither can host a default setup, so neither can conflict: swept.
        if (/HTTP 404/.test(msg) || /Code Security must be enabled/.test(msg)) setup = { state: 'not-configured', languages: [] };
        else if (/not authorized to read code scanning/i.test(msg)) {
          report.unreadable.push(full);
          orgRow.unswept++; report.unswept.push(full);
          continue;
        }
        else { orgRow.unswept++; report.unswept.push(full); report.errors.push(`${full}: default-setup ${safeFailure(e)}`); continue; }
      }
      if (!setup || !['configured', 'not-configured'].includes(setup.state)) {
        orgRow.unswept++; report.unswept.push(full);
        report.errors.push(`${full}: default-setup state unverified`);
        continue;
      }
      const configured = setup.state === 'configured';
      const suppliedLanguages = setup.languages ?? [];
      const validLanguages = Array.isArray(suppliedLanguages) && suppliedLanguages.every(value => typeof value === 'string');
      const languages = validLanguages ? suppliedLanguages : [];
      if (!validLanguages) report.errors.push(`${full}: default-setup languages unverified`);
      if (configured) { orgRow.default_setup++; report.default_setup_configured++; }

      // Advanced workflow: filename heuristic for every repo; content probe (one call
      // per workflow file) only where default setup is configured — that is the only
      // set in which a hit is a conflict, and it keeps the daily call count small.
      let workflows = [];
      try {
        workflows = ghJson(`repos/${full}/contents/.github/workflows`);
        if (!Array.isArray(workflows)) throw new Error('invalid_workflow_directory');
      } catch (e) {
        const msg = String(e.stderr || e.message || e);
        if (scopeFile && /HTTP 404/.test(msg)) {
          orgRow.unswept++; report.unswept.push(full);
          report.errors.push(`${full}: workflows unverified`);
          continue;
        }
        if (!/HTTP 404/.test(msg)) { orgRow.unswept++; report.unswept.push(full); report.errors.push(`${full}: workflows ${safeFailure(e)}`); continue; }
      }
      // Names are only a cheap hint when default setup is off. A configured
      // repository must prove the workflow actually invokes CodeQL and runs in
      // this repository; even codeql.yml may be unrelated or reusable-only.
      const advancedFiles = [];
      let workflowUnknown = !validLanguages;
      for (const w of workflows) {
        if (!w || typeof w !== 'object' || Array.isArray(w) || typeof w.name !== 'string' || !w.name
            || configured && (!/^[A-Za-z0-9_.-]{1,255}$/.test(w.name)
              || w.name.includes('..') || w.type && w.type !== 'file')) {
          report.errors.push(`${full}: malformed workflow directory entry`);
          workflowUnknown = true;
          continue;
        }
        if (!configured) {
          if (ADVANCED_NAMES.test(w.name)) advancedFiles.push(w.name);
          continue;
        }
        if (!/\.ya?ml$/i.test(w.name)) continue;
        try {
          const body = workflowBody(full, w.name);
          const structure = workflowStructure(body);
          if (structure.triggers.length === 1 && structure.triggers[0] === 'workflow_call') continue;
          const result = invokesCodeql(body, full);
          if (result.found) advancedFiles.push(w.name);
          if (result.unknown) {
            report.errors.push(`${full}: unresolved workflow indirection in ${w.name}`);
            workflowUnknown = true;
          }
        } catch (e) {
          // Keep looking for proven conflicts in later files, but fail the coverage.
          report.errors.push(`${full}: could not read ${w.name}: ${safeFailure(e)}`);
          workflowUnknown = true;
        }
      }
      if (workflowUnknown) { orgRow.unswept++; report.unswept.push(full); }
      if (advancedFiles.length) { orgRow.advanced++; report.advanced_workflow++; }
      if (configured && advancedFiles.length) {
        orgRow.conflicts++;
        report.conflicts.push({ repo: full, default_setup_languages: languages, advanced_workflows: advancedFiles });
        log(`CONFLICT ${full}: default-setup=${languages.join(',')} advanced=${advancedFiles.join(',')}`);
      }
      if (!workflowUnknown) report.repos_swept++;
    }
    try {
      log(`${org}: repos=${orgRow.repos} default_setup=${orgRow.default_setup} advanced=${orgRow.advanced} conflicts=${orgRow.conflicts} unswept=${orgRow.unswept}`);
    } catch {
      // Coverage is complete for this organization even when the progress stream fails.
      report.errors.push(`${org}: progress summary unavailable`);
    }
  }

  if (report.conflicts.length) report.status = 'CONFLICT';
  if (report.unswept.length) report.status = report.conflicts.length ? 'CONFLICT_PARTIAL' : 'DEGRADED';
  if (report.repos_swept === 0 && !report.conflicts.length) {
    report.status = 'ERROR'; report.errors.push('zero repos swept — silent zero is not a clean zero');
  }

  return report.status === 'ERROR' || report.unswept.length ? 1
    : report.conflicts.length ? 2 : 0;
}

function writeAll(fd, text) {
  const bytes = Buffer.from(text);
  for (let offset = 0; offset < bytes.length;) {
    const remaining = bytes.length - offset;
    const written = writeSync(fd, bytes, offset, remaining, null);
    if (written <= 0 || written > remaining) throw new Error('short_write');
    offset += written;
  }
}

// Create the output directory and make every new directory entry durable in its parent.
// The output directory's own entry is synced on every run, because an earlier run may have
// been interrupted between creating it and syncing its parent.
function ensureOutputDirectory() {
  // The existing part of the path is checked before anything is created under it.
  let existing = OUT_DIR;
  while (!existsSync(existing)) existing = dirname(existing);
  assertPrivatePath(realpathSync(existing), existing === OUT_DIR);
  mkdirSync(OUT_DIR, { recursive: true, mode: 0o700 });
  // An earlier run may have created several levels and stopped before syncing them, so
  // every entry on the path to the root is synced. Only an ancestor this user can neither read
  // nor write (for example root-owned 0711) is skipped: no entry of this user can be in it.
  for (let cursor = OUT_DIR; dirname(cursor) !== cursor; cursor = dirname(cursor)) {
    const parent = dirname(cursor);
    let fd;
    try {
      fd = openSync(parent, 'r');
    } catch (error) {
      if (error.code !== 'EACCES') throw error;
      try {
        accessSync(parent, fsConstants.W_OK);
      } catch {
        continue;
      }
      throw error;
    }
    try { fsyncSync(fd); } finally { closeSync(fd); }
  }
}

// The output directory is pinned once to its canonical path and inode. Every publication
// path is derived from that canonical path, and the pin is checked again before each write, so a
// redirect of the output path (for example to the scheduled directory) is detected.
let pinned = null;
function pinOutputDirectory() {
  const real = realpathSync(OUT_DIR);
  const fd = openSync(real, fsConstants.O_RDONLY | fsConstants.O_DIRECTORY | fsConstants.O_NOFOLLOW);
  const entry = fstatSync(fd);
  pinned = { real, dev: entry.dev, ino: entry.ino, fd };
  assertPinned();
  assertPrivatePath(real);
}
// Directory entries are synced through the descriptor opened at pinning, never by path.
function fsyncPinned() {
  fsyncSync(pinned.fd);
}
function unpinOutputDirectory() {
  if (pinned) closeSync(pinned.fd);
}

// The output directory belongs to this user and is not writable by others; every ancestor is
// owned by this user or root and writable by others only when sticky (for example /tmp).
function assertPrivatePath(real, isOutput = true) {
  const uid = process.getuid();
  for (let cursor = real; ; cursor = dirname(cursor)) {
    const { uid: owner, mode } = statSync(cursor);
    const shared = (mode & 0o022) !== 0;
    if (cursor === real && isOutput ? owner !== uid || shared
      : (owner !== uid && owner !== 0) || (shared && (mode & 0o1000) === 0)) {
      throw new Error('output_path_not_private');
    }
    if (dirname(cursor) === cursor) return;
  }
}
function assertPinned() {
  const entry = lstatSync(pinned.real);
  if (!entry.isDirectory() || entry.dev !== pinned.dev || entry.ino !== pinned.ino
      || realpathSync(pinned.real) !== pinned.real || realpathSync(OUT_DIR) !== pinned.real) {
    throw new Error('output_directory_changed');
  }
  if (isolatedOutput && existsSync(SCHEDULED_DIR)) {
    const scheduled = statSync(SCHEDULED_DIR);
    if (scheduled.dev === pinned.dev && scheduled.ino === pinned.ino) throw new Error('output_must_be_isolated');
  }
}
const pinnedPath = name => join(pinned.real, name);
// The history file is never followed through a symlink and has no other link.
// A final line left incomplete by an interrupted run is terminated first, so this run's line
// stays parseable on its own. The record is written by one append; a short write is a failed
// publication rather than a continued write that a concurrent appender could interleave.
function appendHistory(text) {
  const flags = fsConstants.O_RDWR | fsConstants.O_APPEND | fsConstants.O_CREAT | fsConstants.O_NOFOLLOW
    | fsConstants.O_NONBLOCK;
  assertPinned();
  const fd = openSync(pinnedPath('history.jsonl'), flags, 0o600);
  try {
    const history = fstatSync(fd);
    if (!history.isFile()) throw new Error('history_not_regular_file');
    // A second name for the history (for example the scheduled history) is never written.
    if (history.nlink !== 1) throw new Error('history_has_other_links');
    try {
      const latest = lstatSync(pinnedPath('latest.json'));
      if (latest.dev === history.dev && latest.ino === history.ino) throw new Error('history_aliases_latest');
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
    }
    const { size } = history;
    let prefix = '';
    if (size > 0) {
      const last = Buffer.alloc(1);
      if (readSync(fd, last, 0, 1, size - 1) !== 1) throw new Error('history_unreadable');
      if (last[0] !== 0x0a) prefix = '\n';
    }
    const record = Buffer.from(prefix + text);
    if (writeSync(fd, record, 0, record.length, null) !== record.length) throw new Error('short_write');
    fsyncSync(fd);
  } finally {
    closeSync(fd);
  }
  fsyncPinned();
}

const TEMPORARY = /^\.latest\.json\.([1-9][0-9]*)\.[0-9a-f]{16}\.tmp$/;
function processAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    // Only a confirmed missing process counts as dead.
    return error.code !== 'ESRCH';
  }
}

// A killed run cannot reach its cleanup. Remove only regular files with this run family's
// temporary name whose writer process no longer exists; never the installation scope.
function removeOrphanedTemporaries() {
  const scope = scopeFile ? statSync(scopeFile) : null;
  for (const name of readdirSync(pinned.real)) {
    const match = TEMPORARY.exec(name);
    if (!match || Number(match[1]) === process.pid || processAlive(Number(match[1]))) continue;
    const path = pinnedPath(name);
    try {
      const entry = lstatSync(path);
      if (!entry.isFile() || (scope && entry.dev === scope.dev && entry.ino === scope.ino)) continue;
      assertPinned();
      unlinkSync(path);
    } catch (error) {
      // A concurrent run already removed it.
      if (error.code !== 'ENOENT') throw error;
    }
  }
}

// The temporary name is unique and created exclusively, so it can never be an existing
// file (for example the installation scope); only that file is removed on failure.
function replaceAtomically(path, text) {
  const temporary = join(dirname(path), `.${basename(path)}.${process.pid}.${randomBytes(8).toString('hex')}.tmp`);
  assertPinned();
  const fd = openSync(temporary, 'wx', 0o600);
  let pending = true;
  try {
    try {
      writeAll(fd, text);
      fsyncSync(fd);
    } finally {
      closeSync(fd);
    }
    assertPinned();
    renameSync(temporary, path);
    pending = false;
    fsyncPinned();
    assertPinned();
  } finally {
    if (pending) {
      try {
        assertPinned();
        unlinkSync(temporary);
      } catch { /* the original error is reported */ }
    }
  }
}

function publishReport() {
  report.finished_at = new Date().toISOString();
  try {
    validateOutputIsolation();
    ensureOutputDirectory();
    pinOutputDirectory();
    validateOutputIsolation(pinned.real);
    removeOrphanedTemporaries();
    appendHistory(JSON.stringify({ at: report.at, status: report.status, swept: report.repos_swept, active: report.repos_active, conflicts: report.conflicts.map(c => c.repo), unswept: report.unswept.length }) + '\n');
    replaceAtomically(pinnedPath('latest.json'), JSON.stringify(report, null, 2) + '\n');
  } catch {
    // The verdict still reaches stdout. Durable publication of this run was not confirmed.
    report.errors.push('report publication failed');
    process.exitCode = 1;
  } finally {
    unpinOutputDirectory();
  }
  return wantJson ? JSON.stringify(report) + '\n'
    : `codeql-conflict-scan ${report.status}: swept ${report.repos_swept}/${report.repos_active} active repos in ${Object.keys(report.orgs).length} orgs; default-setup=${report.default_setup_configured} advanced=${report.advanced_workflow} conflicts=${report.conflicts.length} unswept=${report.unswept.length} unreadable=${report.unreadable.length}\n`;
}

function writeStream(stream, text) {
  if (stream.destroyed) return Promise.resolve(text.length === 0);
  return new Promise(resolve => stream.write(text, error => resolve(!error)));
}

function writeStdout(text) {
  try {
    if (!fstatSync(1).isFile()) return writeStream(process.stdout, text);

    // Node's synchronous stdout stream does not expose short file writes.
    const bytes = Buffer.from(text);
    for (let offset = 0; offset < bytes.length;) {
      const remaining = bytes.length - offset;
      const written = writeSync(1, bytes, offset, remaining, null);
      if (written <= 0 || written > remaining) return false;
      offset += written;
    }
    return true;
  } catch {
    return false;
  }
}

async function deliverOutput(text) {
  // A reader that stops consuming a pipe must not keep the completed scan alive.
  const deadline = setTimeout(() => process.exit(1), 4000);
  try {
    const [delivered] = await Promise.all([writeStdout(text), writeStream(process.stderr, '')]);
    if (!delivered) process.exitCode = 1;
  } finally {
    clearTimeout(deadline);
  }
}

try {
  process.exitCode = collect();
} catch {
  report.status = report.conflicts.length ? 'CONFLICT_PARTIAL' : 'ERROR';
  const incomplete = new Set(report.unswept);
  for (const [scope, orgRow] of pendingScopes) {
    if (incomplete.has(scope)) continue;
    incomplete.add(scope);
    if (orgRow) orgRow.unswept++;
  }
  report.unswept = [...incomplete];
  report.errors.push('collection stopped before all repositories could be verified');
  process.exitCode = 1;
}
await deliverOutput(publishReport());
