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
//   0 = swept, no conflict     2 = conflict(s) found     1 = scan or output delivery incomplete
// A partial sweep is reported as status=DEGRADED with the unswept repos named; it is
// NOT a clean zero. The autonomy digest renders this file and flags staleness.
//
// Usage: node codeql-conflict-scan.mjs [--json] [--org <login>]... [--quiet]
// Installation canary: --installation-scope <approved.json> --output-dir <isolated-dir>

import { execFileSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, chmodSync, rmSync, lstatSync, realpathSync,
  accessSync, closeSync, constants, fstatSync, fsyncSync, openSync, readSync,
  renameSync, statSync, unlinkSync, writeFileSync, writeSync } from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { delimiter, dirname, isAbsolute, join, parse, resolve, sep } from 'node:path';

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

const probeScript = fileURLToPath(new URL('./codeql_workflow_probe.rb', import.meta.url));
const rubyPath = (process.env.PATH || '/usr/bin:/bin').split(delimiter).filter(isAbsolute);
function findRuby() {
  for (const dir of rubyPath) {
    try {
      const interpreter = realpathSync(join(dir, 'ruby'));
      if (!lstatSync(interpreter).isFile()) continue;
      accessSync(interpreter, constants.X_OK);
      return interpreter;
    } catch (error) {
      if (!['ENOENT', 'ENOTDIR', 'EACCES'].includes(error.code)) throw error;
    }
  }
  throw new Error('ruby_interpreter_unavailable');
}
const onlyOrgs = [];
let scopeFile, scopeIdentity, isolatedOutput, wantJson, quiet, ruby, destination, isolatedGhConfig;
let argumentsValidated = false;

function readArguments(args) {
  wantJson = args.includes('--json');
  quiet = args.includes('--quiet');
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
      // Let the filesystem resolve components in order, including links and '..'.
      const cwd = process.cwd();
      scopeFile = isAbsolute(value) ? value : cwd + (cwd.endsWith(sep) ? '' : sep) + value;
    }
    if (arg === '--output-dir') {
      if (isolatedOutput) throw new Error('invalid_arguments');
      // Do not collapse parent traversal before checking directory identities.
      if (value.split(sep).includes('..')) throw new Error('invalid_output_path');
      isolatedOutput = resolve(value);
    }
  }
  if (Boolean(scopeFile) !== Boolean(isolatedOutput) || scopeFile && onlyOrgs.length) {
    throw new Error('invalid_arguments');
  }
}
const HOME_DIR = resolve(homedir());
const SCHEDULED_DIR = join(HOME_DIR, '.merglbot', 'codeql-conflict');
const LATEST = 'latest.json';
const HISTORY = 'history.jsonl';
const LATEST_STAGE = '.report-latest.pending';
// Keep these basenames in sync with the Ruby publication helper.
const REPORT_FILES = [LATEST, HISTORY, '.report.lock', '.report-journal', '.report-journal.pending', LATEST_STAGE];
const SCOPE_MAX_BYTES = 65536;
const OUTPUT_UID = BigInt(process.geteuid());

function outputStat(path) {
  return lstatSync(path, { bigint: true, throwIfNoEntry: false });
}

function sameInode(a, b) {
  return a && b && a.dev === b.dev && a.ino === b.ino;
}

function checkReportFile(stat) {
  if (stat && (!stat.isFile() || stat.nlink !== 1n || stat.uid !== OUTPUT_UID || (stat.mode & 0o022n))) {
    throw new Error('unsafe_report_destination');
  }
}

function localPath(path) {
  // macOS exposes root-owned aliases for these two system directories.
  if (process.platform === 'darwin') {
    const alias = ['/var', '/tmp'].find(root => path === root || path.startsWith(root + sep));
    if (alias) {
      const stat = lstatSync(alias);
      if (stat.isSymbolicLink() && stat.uid === 0 && realpathSync(alias) === '/private' + alias) {
        return '/private' + path;
      }
    }
  }
  return path;
}

function referencedStat(path) {
  try {
    return statSync(path, { bigint: true, throwIfNoEntry: false });
  } catch (error) {
    if (error.code !== 'ENOTDIR') throw error;
    return undefined;
  }
}

function scheduledReference(path) {
  try {
    return realpathSync(path);
  } catch (error) {
    // Resolve an existing parent even when this installation has no report yet.
    const parent = dirname(path);
    if (error.code !== 'ENOENT' || parent === path || outputStat(path)) throw error;
    return join(scheduledReference(parent), parse(path).base);
  }
}

function assertIsolatedPath(target, scheduled) {
  const requested = target.toLowerCase();
  for (const directory of [scheduled, scheduledReference(scheduled)]) {
    if (requested === directory.toLowerCase() || REPORT_FILES.some(file => {
      const entry = join(directory, file);
      const reserved = entry.toLowerCase();
      // A reserved symlink makes the scheduled publication path unverifiable,
      // including when its target does not exist yet.
      return requested === reserved || requested.startsWith(reserved + sep) || outputStat(entry)?.isSymbolicLink();
    })) throw new Error('output_must_be_isolated');
  }
}

function checkOutputAcl(paths) {
  if (process.platform !== 'darwin') return;
  try {
    execFileSync(ruby, [probeScript, 'check-acl', ...paths], {
      timeout: 5000, env: { PATH: rubyPath.join(delimiter) },
      stdio: ['ignore', 'pipe', 'pipe'],
    });
  } catch (error) {
    const category = String(error.stderr || '').trim();
    throw new Error(category === 'unsafe_report_acl' ? category : 'report_acl_unverified');
  }
}

function syncOutputParent(parent, parentStat, createdChild) {
  // Darwin's O_SEARCH is O_EXEC | O_DIRECTORY (sys/fcntl.h). Syncing a
  // directory entry needs no permission to list the parent's contents.
  const access = process.platform === 'darwin' ? 0x40000000 : constants.O_RDONLY;
  let fd;
  try {
    fd = openSync(parent, access | constants.O_DIRECTORY | constants.O_NOFOLLOW);
  } catch (error) {
    // On Linux an established search-only ancestor cannot be opened for fsync.
    // Only skip it if this process could not have created its child.
    if (process.platform !== 'linux' || error.code !== 'EACCES' || createdChild) throw error;
    if (!sameInode(outputStat(parent), parentStat)) throw new Error('report_directory_changed');
    try {
      accessSync(parent, constants.W_OK);
    } catch (writeError) {
      if (writeError.code === 'EACCES') return;
      throw writeError;
    }
    throw error;
  }
  try {
    if (!sameInode(fstatSync(fd, { bigint: true }), parentStat)) throw new Error('report_directory_changed');
    fsyncSync(fd);
  } finally {
    closeSync(fd);
  }
}

function outputDirectory({ create = false } = {}) {
  const target = localPath(isolatedOutput || SCHEDULED_DIR);
  const scheduledPath = localPath(SCHEDULED_DIR);
  if (isolatedOutput) assertIsolatedPath(target, scheduledPath);

  let path = parse(target).root;
  let stat = outputStat(path);
  const parents = [];
  let checkedBeforeCreate = false;
  for (const component of target.slice(path.length).split(sep).filter(Boolean)) {
    const parent = path;
    const edge = { parent, stat, createdChild: false };
    parents.push(edge);
    path = join(path, component);
    if (create && !outputStat(path)) {
      if (!checkedBeforeCreate) {
        checkOutputAcl(parents.map(({ parent }) => parent));
        checkedBeforeCreate = true;
      }
      if (!sameInode(outputStat(parent), edge.stat)) throw new Error('report_directory_changed');
      if (isolatedOutput && (sameInode(edge.stat, referencedStat(scheduledPath))
          || (component.toLowerCase() === parse(scheduledPath).base.toLowerCase()
              && sameInode(edge.stat, referencedStat(dirname(scheduledPath)))))) {
        throw new Error('output_must_be_isolated');
      }
      try {
        mkdirSync(path, { mode: 0o700 });
        edge.createdChild = true;
      } catch (error) {
        if (error.code !== 'EEXIST') throw error;
      }
    }
    stat = outputStat(path);
    if (!stat?.isDirectory()) throw new Error('unsafe_report_directory');
    if (path !== target && ((stat.uid !== 0n && stat.uid !== OUTPUT_UID)
        || ((stat.mode & 0o022n) && !(stat.mode & 0o1000n)))) {
      throw new Error('unsafe_report_ancestor');
    }
    if (isolatedOutput && sameInode(stat, referencedStat(scheduledPath))) {
      throw new Error('output_must_be_isolated');
    }
  }
  if (!stat?.isDirectory() || stat.uid !== OUTPUT_UID || (stat.mode & 0o022n)) {
    throw new Error('unsafe_report_directory');
  }
  if (isolatedOutput) assertReportsDisjoint(path, scheduledPath);
  const directories = [...parents.map(({ parent }) => parent), path];
  if (create) {
    const paths = [...directories];
    for (const file of REPORT_FILES) {
      const full = join(path, file);
      const fileStat = outputStat(full);
      checkReportFile(fileStat);
      if (fileStat) paths.push(full);
    }
    checkOutputAcl(paths);
    // Existing names may have been created by an interrupted or concurrent
    // invocation. Make the entire path durable before starting collection.
    for (const edge of parents.reverse()) syncOutputParent(edge.parent, edge.stat, edge.createdChild);
  }
  return { path, stat, directories };
}

function initialize() {
  readArguments(process.argv.slice(2));
  argumentsValidated = true;
  if (scopeFile) {
    scopeIdentity = referencedStat(scopeFile);
    assertScopeOutsideReports();
  }
  checkReportDescriptor(1, 'stdout');
  checkReportDescriptor(2, 'stderr');
  ruby = findRuby();
  destination = outputDirectory({ create: true });
  if (outputStat(join(destination.path, LATEST_STAGE))) throw new Error('stale_report_stage');
  if (scopeFile) {
    // Bind a relative TMPDIR to the invocation directory before publication changes cwd.
    isolatedGhConfig = mkdtempSync(join(resolve(tmpdir()), 'merglbot-codeql-gh-'));
    chmodSync(isolatedGhConfig, 0o700);
    process.on('exit', () => rmSync(isolatedGhConfig, { recursive: true, force: true }));
  }
}

function assertScopeOutsideReports() {
  if (!scopeFile) return;
  if (!scopeIdentity?.isFile() || !sameInode(scopeIdentity, referencedStat(scopeFile))) {
    throw new Error('invalid_installation_scope');
  }
  // stat resolves components through the filesystem and compares real identities,
  // including aliases on case-insensitive filesystems.
  for (const directory of [SCHEDULED_DIR, isolatedOutput]) {
    if (REPORT_FILES.some(file => sameInode(scopeIdentity, referencedStat(join(directory, file))))) {
      throw new Error('installation_scope_report_alias');
    }
  }
}

function assertReportsDisjoint(destinationPath, scheduledPath) {
  const scheduled = REPORT_FILES.map(file => referencedStat(join(scheduledPath, file)));
  if (REPORT_FILES.some(file => {
    const local = outputStat(join(destinationPath, file));
    return scheduled.some(stat => sameInode(local, stat));
  })) throw new Error('output_must_be_isolated');
}

function readScopeBytes(file) {
  const fd = openSync(file, constants.O_RDONLY | constants.O_NONBLOCK);
  try {
    const input = fstatSync(fd, { bigint: true });
    if (!input.isFile() || !sameInode(input, scopeIdentity)) throw new Error('invalid_installation_scope');

    const bytes = Buffer.alloc(SCOPE_MAX_BYTES + 1);
    let length = 0;
    while (length < bytes.length) {
      const read = readSync(fd, bytes, length, bytes.length - length, null);
      if (read === 0) break;
      length += read;
    }
    if (length > SCOPE_MAX_BYTES) throw new Error('invalid_installation_scope');
    return bytes.subarray(0, length);
  } finally {
    closeSync(fd);
  }
}

function readInstallationScope(file) {
  const scope = JSON.parse(readScopeBytes(file));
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
  const parsed = execFileSync(ruby, [probeScript], {
    input: body, encoding: 'utf8', timeout: 5000, maxBuffer: 1024 * 1024,
    env: { PATH: rubyPath.join(delimiter) },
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
function log(msg) {
  if (!quiet && safeStderr()) process.stderr.write(msg + '\n');
}
function safeFailure(error) {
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
      report.errors.push(`org discovery failed: ${safeFailure(e)}`);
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

function assertDestination() {
  const current = outputDirectory();
  if (current.path !== destination.path || !sameInode(current.stat, destination.stat)
      || !sameInode(outputStat('.'), destination.stat)) {
    throw new Error('report_directory_changed');
  }
  const stats = REPORT_FILES.map(file => outputStat(file));
  for (const stat of stats) checkReportFile(stat);
  const [latest, history] = stats;
  if (sameInode(latest, history)) throw new Error('report_files_alias');
  checkOutputAcl([...current.directories,
    ...REPORT_FILES.filter((_, index) => stats[index]).map(file => join(current.path, file))]);
  return { latest, history };
}

function verifyReportDescriptor(fd, name) {
  const actual = fstatSync(fd, { bigint: true });
  checkReportFile(actual);
  if (!sameInode(actual, outputStat(name))) throw new Error('report_files_changed');
  return actual;
}

function assertPublicationStreams(stage, history) {
  for (const [fd, name] of [[1, 'stdout'], [2, 'stderr']]) {
    const stream = checkReportDescriptor(fd, name);
    if (sameInode(stream, stage) || sameInode(stream, history)) {
      throw new Error(`report_${name}_alias`);
    }
  }
}

function checkReportDescriptor(fd, name) {
  const stream = fstatSync(fd, { bigint: true });
  if (scopeFile && (sameInode(stream, scopeIdentity) || sameInode(stream, referencedStat(scopeFile)))) {
    throw new Error(`installation_scope_${name}_alias`);
  }
  const directories = isolatedOutput ? [SCHEDULED_DIR, isolatedOutput] : [SCHEDULED_DIR];
  for (const directory of directories) {
    if (REPORT_FILES.some(file => sameInode(stream, referencedStat(join(directory, file))))) {
      throw new Error(`report_${name}_alias`);
    }
  }
  return stream;
}

function safeStderr() {
  try {
    // Argument parsing may have stopped before discovering the output path.
    if (!argumentsValidated && fstatSync(2, { bigint: true }).isFile()) return false;
    checkReportDescriptor(2, 'stderr');
    return true;
  } catch {
    return false;
  }
}

function failureDiagnostic(error) {
  const category = /^[a-z_]+$/.test(error.message) ? error.message : 'report_publication_failed';
  return `codeql-conflict-scan: ${category}\n`;
}

function openLatestStage(flags) {
  try {
    return openSync(LATEST_STAGE, flags, 0o600);
  } catch (error) {
    if (error.code === 'EEXIST') throw new Error('stale_report_stage');
    throw error;
  }
}

function appendHistory(fd, offset, row) {
  if (verifyReportDescriptor(fd, HISTORY).size !== offset) throw new Error('report_history_changed');
  if (offset > 0n) {
    const boundary = Buffer.alloc(1);
    const read = readSync(fd, boundary, 0, 1, offset - 1n);
    if (read !== 1 || boundary[0] !== 0x0a) throw new Error('invalid_history_tail');
  }

  writeFileSync(fd, row);
  fsyncSync(fd);
  const actual = Buffer.alloc(row.length);
  let length = 0;
  while (length < actual.length) {
    const read = readSync(fd, actual, length, actual.length - length, offset + BigInt(length));
    if (read === 0) throw new Error('report_history_append_unverified');
    length += read;
  }
  if (!actual.equals(row) || verifyReportDescriptor(fd, HISTORY).size !== offset + BigInt(row.length)) {
    throw new Error('report_history_append_unverified');
  }
}

function publishReport(json) {
  // Relative writes remain bound to this directory even if its name changes.
  process.chdir(destination.path);
  const { latest: expectedLatest, history: expectedHistory } = assertDestination();
  assertScopeOutsideReports();
  checkReportDescriptor(1, 'stdout');
  checkReportDescriptor(2, 'stderr');
  const row = Buffer.from(JSON.stringify({ at: report.at, status: report.status, swept: report.repos_swept,
    active: report.repos_active, conflicts: report.conflicts.map(conflict => conflict.repo),
    unswept: report.unswept.length }) + '\n');
  const safe = constants.O_NOFOLLOW | constants.O_NONBLOCK;
  const exclusive = constants.O_CREAT | constants.O_EXCL;
  const stage = openLatestStage(constants.O_WRONLY | exclusive | safe);
  let stageIdentity, renamed = false;
  try {
    stageIdentity = fstatSync(stage, { bigint: true });
    const flags = constants.O_RDWR | constants.O_APPEND | safe | (expectedHistory ? 0 : exclusive);
    const history = openSync(HISTORY, flags, 0o600);
    try {
      assertDestination();
      assertScopeOutsideReports();
      const historyIdentity = verifyReportDescriptor(history, HISTORY);
      if (expectedHistory && !sameInode(historyIdentity, expectedHistory)) {
        throw new Error('report_files_changed');
      }
      if (sameInode(verifyReportDescriptor(stage, LATEST_STAGE), historyIdentity)) {
        throw new Error('report_files_alias');
      }
      assertPublicationStreams(stageIdentity, historyIdentity);
      writeFileSync(stage, json);
      fsyncSync(stage);
      assertPublicationStreams(stageIdentity, historyIdentity);
      appendHistory(history, historyIdentity.size, row);
      verifyReportDescriptor(stage, LATEST_STAGE);
      const latest = outputStat(LATEST);
      if (latest ? !sameInode(latest, expectedLatest) : expectedLatest) {
        throw new Error('report_files_changed');
      }
      renameSync(LATEST_STAGE, LATEST);
      renamed = true;
      syncOutputParent('.', destination.stat, true);
    } finally {
      closeSync(history);
    }
  } finally {
    try {
      if (!renamed && sameInode(stageIdentity, outputStat(LATEST_STAGE))) unlinkSync(LATEST_STAGE);
    } finally {
      closeSync(stage);
    }
  }
}

function writeStream(stream, text) {
  if (stream.destroyed) return Promise.resolve(text.length === 0);
  return new Promise(resolve => stream.write(text, error => resolve(!error)));
}

function writeStdout(text) {
  if (!text) return true;
  try {
    if (!checkReportDescriptor(1, 'stdout').isFile()) return writeStream(process.stdout, text);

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

async function deliverOutput(stdout, stderr = '') {
  // A reader that stops consuming a pipe must not keep the completed scan alive.
  const deadline = setTimeout(() => process.exit(1), 4000);
  try {
    const [delivered] = await Promise.all([
      writeStdout(stdout),
      safeStderr() ? writeStream(process.stderr, stderr) : true,
    ]);
    if (!delivered) process.exitCode = 1;
  } finally {
    clearTimeout(deadline);
  }
}

async function run() {
  try {
    initialize();
  } catch (error) {
    process.exitCode = 1;
    await deliverOutput('', failureDiagnostic(error));
    return;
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
  report.finished_at = new Date().toISOString();
  let stdout = '', stderr = '';
  try {
    publishReport(JSON.stringify(report, null, 2) + '\n');
    stdout = wantJson ? JSON.stringify(report) + '\n'
      : `codeql-conflict-scan ${report.status}: swept ${report.repos_swept}/${report.repos_active} active repos in ${Object.keys(report.orgs).length} orgs; default-setup=${report.default_setup_configured} advanced=${report.advanced_workflow} conflicts=${report.conflicts.length} unswept=${report.unswept.length} unreadable=${report.unreadable.length}\n`;
  } catch (error) {
    process.exitCode = 1;
    stderr = failureDiagnostic(error);
  }
  await deliverOutput(stdout, stderr);
}
await run();
