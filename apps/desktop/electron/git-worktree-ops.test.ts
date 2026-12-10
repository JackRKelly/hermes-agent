import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

import { test, vi } from 'vitest'

import {
  addWorktree,
  ensureGitRepo,
  listBaseBranches,
  listBranches,
  parseWorktrees,
  removeWorktree,
  sanitizeBranch,
  switchBranch
} from './git-worktree-ops'

test('sanitizeBranch: spaces → hyphens, forbidden chars dropped, edges trimmed', () => {
  assert.equal(sanitizeBranch('beach vibes'), 'beach-vibes')
  assert.equal(sanitizeBranch('feat/cool thing'), 'feat/cool-thing')
  assert.equal(sanitizeBranch('  wip~^:? '), 'wip')
  assert.equal(sanitizeBranch('///'), '')
})

test('parseWorktrees: main checkout + linked worktree', () => {
  const out = [
    'worktree /repo',
    'HEAD abc123',
    'branch refs/heads/main',
    '',
    'worktree /repo/.worktrees/feat',
    'HEAD def456',
    'branch refs/heads/hermes/feat',
    ''
  ].join('\n')

  const trees = parseWorktrees(out)

  assert.equal(trees.length, 2)
  assert.equal(trees[0].path, '/repo')
  assert.equal(trees[0].branch, 'main')
  assert.equal(trees[1].path, '/repo/.worktrees/feat')
  assert.equal(trees[1].branch, 'hermes/feat')
})

test('parseWorktrees: detached + locked flags', () => {
  const out = ['worktree /repo/wt', 'HEAD abc', 'detached', 'locked reason', ''].join('\n')
  const trees = parseWorktrees(out)

  assert.equal(trees.length, 1)
  assert.equal(trees[0].detached, true)
  assert.equal(trees[0].locked, true)
  assert.equal(trees[0].branch, null)
})

test('parseWorktrees: empty input', () => {
  assert.deepEqual(parseWorktrees(''), [])
})

test('ensureGitRepo: inits a plain dir with a root commit so worktrees branch', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-wt-'))
  const git = (...args) => execFileSync('git', args, { cwd: dir }).toString().trim()

  try {
    await ensureGitRepo('git', dir)
    assert.match(git('rev-parse', '--verify', 'HEAD'), /^[0-9a-f]{7,}$/)

    // The whole point: a worktree can now branch off the seeded root commit.
    execFileSync('git', ['worktree', 'add', '-b', 'wt', path.join(dir, '.worktrees', 'wt')], { cwd: dir })
    assert.ok(fs.existsSync(path.join(dir, '.worktrees', 'wt')))

    // Idempotent: an already-committed repo gets no extra commit.
    await ensureGitRepo('git', dir)
    assert.equal(git('rev-list', '--count', 'HEAD'), '1')
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('switchBranch: switches a normal checkout branch', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-switch-'))
  const git = (...args) => execFileSync('git', args, { cwd: dir }).toString().trim()

  try {
    await ensureGitRepo('git', dir)
    execFileSync('git', ['branch', 'feature'], { cwd: dir })

    await switchBranch(dir, 'feature', 'git')

    assert.equal(git('branch', '--show-current'), 'feature')
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('listBranches: lists locals and flags the checked-out branch', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-branches-'))

  try {
    await ensureGitRepo('git', dir)
    const current = execFileSync('git', ['branch', '--show-current'], { cwd: dir }).toString().trim()
    execFileSync('git', ['branch', 'feature'], { cwd: dir })

    const branches = await listBranches(dir, 'git')
    const names = branches.map(b => b.name).sort()

    assert.deepEqual(names, [current, 'feature'].sort())
    // The repo's own checkout is flagged; the unused branch is convertible.
    assert.equal(branches.find(b => b.name === current).checkedOut, true)
    assert.equal(branches.find(b => b.name === current).isDefault, true)
    assert.equal(fs.realpathSync(branches.find(b => b.name === current).worktreePath), fs.realpathSync(dir))
    assert.equal(branches.find(b => b.name === 'feature').checkedOut, false)
    assert.equal(branches.find(b => b.name === 'feature').isDefault, false)
    assert.equal(branches.find(b => b.name === 'feature').worktreePath, null)
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('listBranches: flags a free default branch as default, not checked out', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-branches-default-'))
  const git = (...args) => execFileSync('git', args, { cwd: dir }).toString().trim()

  try {
    await ensureGitRepo('git', dir)
    const trunk = git('branch', '--show-current')
    execFileSync('git', ['switch', '-c', 'rawr'], { cwd: dir })

    const branches = await listBranches(dir, 'git')
    const defaultBranch = branches.find(b => b.name === trunk)

    assert.equal(defaultBranch.checkedOut, false)
    assert.equal(defaultBranch.isDefault, true)
    assert.equal(defaultBranch.worktreePath, null)
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('listBranches: a branch claimed by a worktree is flagged checked out', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-branches-wt-'))

  try {
    await ensureGitRepo('git', dir)
    execFileSync('git', ['branch', 'feature'], { cwd: dir })
    // addWorktree converts the existing "feature" branch into a worktree.
    const result = await addWorktree(dir, { existingBranch: 'feature' }, 'git')

    assert.equal(result.branch, 'feature')
    assert.ok(fs.existsSync(result.path))

    const branches = await listBranches(dir, 'git')

    assert.equal(branches.find(b => b.name === 'feature').checkedOut, true)
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('listBranches: empty on a non-repo path', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-nonrepo-'))

  try {
    assert.deepEqual(await listBranches(dir, 'git'), [])
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('addWorktree: existingBranch checks the branch out without a new branch', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-convert-'))
  const git = (...args) => execFileSync('git', args, { cwd: dir }).toString().trim()

  try {
    await ensureGitRepo('git', dir)
    execFileSync('git', ['branch', 'cool/feature'], { cwd: dir })

    const before = git('branch', '--list').split('\n').length
    const result = await addWorktree(dir, { existingBranch: 'cool/feature' }, 'git')

    // No new branch was created — only the existing one is checked out.
    assert.equal(git('branch', '--list').split('\n').length, before)
    assert.equal(result.branch, 'cool/feature')
    // Dir is named off the branch slug, nested under the main repo's .worktrees.
    assert.match(result.path, /[/\\]\.worktrees[/\\]cool-feature/)
    assert.equal(
      execFileSync('git', ['branch', '--show-current'], { cwd: result.path }).toString().trim(),
      'cool/feature'
    )
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('addWorktree: existing default branch switches the main checkout, not .worktrees/main', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-convert-default-'))
  const git = (...args) => execFileSync('git', args, { cwd: dir }).toString().trim()

  try {
    await ensureGitRepo('git', dir)
    const trunk = git('branch', '--show-current')
    execFileSync('git', ['switch', '-c', 'rawr'], { cwd: dir })

    const result = await addWorktree(dir, { existingBranch: trunk }, 'git')

    assert.equal(result.branch, trunk)
    assert.equal(fs.realpathSync(result.path), fs.realpathSync(dir))
    assert.equal(git('branch', '--show-current'), trunk)
    assert.equal(fs.existsSync(path.join(dir, '.worktrees', trunk)), false)
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('listBaseBranches: lists local branches and flags the default', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-base-branches-'))
  const git = (...args) => execFileSync('git', args, { cwd: dir }).toString().trim()

  try {
    await ensureGitRepo('git', dir)
    const trunk = git('branch', '--show-current')
    execFileSync('git', ['branch', 'feature'], { cwd: dir })

    const branches = await listBaseBranches(dir, 'git')
    const names = branches.map(b => b.name).sort()

    assert.deepEqual(names, [trunk, 'feature'].sort())
    // No remote → all local.
    assert.equal(
      branches.every(b => !b.isRemote),
      true
    )
    // The trunk is flagged as the default.
    assert.equal(branches.find(b => b.name === trunk).isDefault, true)
    assert.equal(branches.find(b => b.name === 'feature').isDefault, false)
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('listBaseBranches: empty on a non-repo path', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-base-nonrepo-'))

  try {
    assert.deepEqual(await listBaseBranches(dir, 'git'), [])
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('addWorktree: base param branches off a specified local branch', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-base-add-'))
  const git = (...args) => execFileSync('git', args, { cwd: dir }).toString().trim()

  try {
    await ensureGitRepo('git', dir)
    execFileSync('git', ['branch', 'staging'], { cwd: dir })

    const result = await addWorktree(
      dir,
      { base: 'staging', branch: 'new-from-staging', name: 'new-from-staging' },
      'git'
    )

    assert.equal(result.branch, 'new-from-staging')
    assert.equal(git('-C', result.path, 'merge-base', 'HEAD', 'staging').length > 0, true)
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('addWorktree: base origin/main does not set up upstream tracking', async () => {
  // Two repos: a bare "remote" and a clone, so origin/main resolves as a
  // remote-tracking ref — the condition that triggers auto-tracking.
  const remoteDir = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-remote-'))
  const cloneDir = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-clone-'))
  const git = (...args) => execFileSync('git', args, { cwd: cloneDir }).toString().trim()

  try {
    // Seed the remote with a commit on main. Inline identity so it works
    // on CI runners with no global git config.
    execFileSync('git', ['init', '-b', 'main', remoteDir])
    execFileSync('git', [
      '-C',
      remoteDir,
      '-c',
      'user.email=hermes@localhost',
      '-c',
      'user.name=Hermes',
      'commit',
      '--allow-empty',
      '-m',
      'root'
    ])

    // Clone so origin/main exists as a remote-tracking ref.
    execFileSync('git', ['clone', remoteDir, cloneDir])

    const result = await addWorktree(
      cloneDir,
      { base: 'origin/main', branch: 'feature-branch', name: 'feature-branch' },
      'git'
    )

    assert.equal(result.branch, 'feature-branch')

    // The new branch must NOT have an upstream — like `git checkout origin/main
    // && git checkout -b feature-branch`, not `git worktree add -b … origin/main`.
    let hasUpstream = true

    try {
      execFileSync('git', ['-C', result.path, 'rev-parse', '--abbrev-ref', '--symbolic-full-name', '@{u}'])
    } catch {
      hasUpstream = false
    }

    assert.equal(hasUpstream, false)
  } finally {
    fs.rmSync(remoteDir, { recursive: true, force: true })
    fs.rmSync(cloneDir, { recursive: true, force: true })
  }
})

// A tag-pinned narrow clone (`--single-branch --branch v0`), the shape older
// installers made: remote.origin.fetch maps only the tag, so no branch has a
// tracking ref. The remote has `main` and `feature` one commit past the tag.
// Returns both paths and the tip. The caller must remove them.
const IDENT = ['-c', 'user.email=hermes@localhost', '-c', 'user.name=Hermes']

function seedNarrowClone(label) {
  const remoteDir = fs.mkdtempSync(path.join(os.tmpdir(), `hermes-${label}-remote-`))
  const cloneDir = fs.mkdtempSync(path.join(os.tmpdir(), `hermes-${label}-clone-`))
  execFileSync('git', ['init', '-q', '-b', 'main', remoteDir])
  execFileSync('git', ['-C', remoteDir, ...IDENT, 'commit', '-q', '--allow-empty', '-m', 'root'])
  execFileSync('git', ['-C', remoteDir, 'tag', 'v0'])
  execFileSync('git', ['-C', remoteDir, ...IDENT, 'commit', '-q', '--allow-empty', '-m', 'tip'])
  execFileSync('git', ['-C', remoteDir, 'branch', 'feature'])
  const tip = execFileSync('git', ['-C', remoteDir, 'rev-parse', 'HEAD']).toString().trim()

  execFileSync('git', ['clone', '-q', '--single-branch', '--branch', 'v0', remoteDir, cloneDir])

  return { cloneDir, remoteDir, tip }
}

test('addWorktree: base origin/main resolves on a tag-pinned narrow clone', async () => {
  // A by-name `git fetch origin main` on a tag-only refspec writes FETCH_HEAD
  // and never origin/main.
  const { cloneDir, remoteDir, tip } = seedNarrowClone('narrow-base')

  try {
    const result = await addWorktree(cloneDir, { base: 'origin/main', branch: 'from-main', name: 'from-main' }, 'git')

    const head = execFileSync('git', ['-C', result.path, 'rev-parse', 'HEAD']).toString().trim()

    assert.equal(head, tip)
    assert.equal(result.branch, 'from-main')
    assert.throws(() =>
      execFileSync('git', ['-C', cloneDir, 'rev-parse', '--abbrev-ref', '--symbolic-full-name', 'from-main@{u}'], {
        stdio: 'ignore'
      })
    )
  } finally {
    fs.rmSync(remoteDir, { recursive: true, force: true })
    fs.rmSync(cloneDir, { recursive: true, force: true })
  }
})

const fetchConfig = cloneDir =>
  execFileSync('git', ['-C', cloneDir, 'config', '--get-all', 'remote.origin.fetch']).toString().trim()

test('addWorktree: a remote branch on a tag-pinned narrow clone becomes a tracking local branch', async () => {
  const { cloneDir, remoteDir, tip } = seedNarrowClone('narrow-convert')

  try {
    const result = await addWorktree(cloneDir, { existingBranch: 'origin/feature' }, 'git')

    const inTree = (...args) =>
      execFileSync('git', ['-C', result.path, ...args])
        .toString()
        .trim()

    assert.equal(result.branch, 'feature')
    assert.equal(inTree('rev-parse', 'HEAD'), tip)
    assert.equal(inTree('rev-parse', '--abbrev-ref', '--symbolic-full-name', '@{u}'), 'origin/feature')
  } finally {
    fs.rmSync(remoteDir, { recursive: true, force: true })
    fs.rmSync(cloneDir, { recursive: true, force: true })
  }
})

test('addWorktree: a remote branch that does not exist leaves the fetch config alone', async () => {
  // A configured refspec whose source is missing makes every later plain
  // `git fetch` fail, so a typo must never be registered on the remote.
  const narrow = seedNarrowClone('narrow-typo')
  const normal = seedRemoteAndClone('normal-typo', [])

  try {
    for (const cloneDir of [narrow.cloneDir, normal.cloneDir]) {
      const before = fetchConfig(cloneDir)

      await assert.rejects(addWorktree(cloneDir, { existingBranch: 'origin/typo' }, 'git'))
      assert.equal(fetchConfig(cloneDir), before)
      execFileSync('git', ['-C', cloneDir, 'fetch', '-q'])
    }
  } finally {
    for (const dir of [narrow.remoteDir, narrow.cloneDir, normal.remoteDir, normal.cloneDir]) {
      fs.rmSync(dir, { recursive: true, force: true })
    }
  }
})

test('addWorktree: converting a remote branch on a normal clone adds no fetch refspec', async () => {
  const { cloneDir, remoteDir } = seedRemoteAndClone('normal-convert-config', ['teammate-work'])

  try {
    const before = fetchConfig(cloneDir)

    await addWorktree(cloneDir, { existingBranch: 'origin/teammate-work' }, 'git')
    assert.equal(fetchConfig(cloneDir), before)
  } finally {
    fs.rmSync(remoteDir, { recursive: true, force: true })
    fs.rmSync(cloneDir, { recursive: true, force: true })
  }
})

test('addWorktree: a local slash branch named like a remote branch stays local', async () => {
  // Without this, "origin/feature" (a local branch) became a new `feature`
  // tracking the remote branch of the same name, after a network fetch.
  const { cloneDir, remoteDir, tip } = seedNarrowClone('narrow-local-slash')

  try {
    execFileSync('git', ['-C', cloneDir, 'branch', 'origin/feature'])
    const local = execFileSync('git', ['-C', cloneDir, 'rev-parse', 'refs/heads/origin/feature']).toString().trim()

    assert.notEqual(local, tip)

    const result = await addWorktree(cloneDir, { existingBranch: 'origin/feature' }, 'git')
    const head = execFileSync('git', ['-C', result.path, 'rev-parse', 'HEAD']).toString().trim()
    const remoteRefs = execFileSync('git', ['-C', cloneDir, 'for-each-ref', 'refs/remotes']).toString().trim()

    assert.equal(result.branch, 'origin/feature')
    assert.equal(head, local)
    assert.equal(remoteRefs, '')
  } finally {
    fs.rmSync(remoteDir, { recursive: true, force: true })
    fs.rmSync(cloneDir, { recursive: true, force: true })
  }
})

test('addWorktree: a valid branch the sanitizer would rewrite is still refreshed as a base', async () => {
  const { cloneDir, remoteDir } = seedRemoteAndClone('plus-base', ['fix+1'])

  try {
    execFileSync('git', ['-C', remoteDir, 'checkout', '-q', 'fix+1'])
    execFileSync('git', ['-C', remoteDir, ...IDENT, 'commit', '-q', '--allow-empty', '-m', 'moved after the clone'])
    const moved = execFileSync('git', ['-C', remoteDir, 'rev-parse', 'HEAD']).toString().trim()

    const result = await addWorktree(cloneDir, { base: 'origin/fix+1', branch: 'x', name: 'x' }, 'git')
    const head = execFileSync('git', ['-C', result.path, 'rev-parse', 'HEAD']).toString().trim()

    assert.equal(head, moved)
  } finally {
    fs.rmSync(remoteDir, { recursive: true, force: true })
    fs.rmSync(cloneDir, { recursive: true, force: true })
  }
})

test('addWorktree: a glob base is not turned into a fetch of every branch', async () => {
  const { cloneDir, remoteDir } = seedNarrowClone('narrow-glob')

  try {
    await assert.rejects(addWorktree(cloneDir, { base: 'origin/*', name: 'glob' }, 'git'))

    const remoteRefs = execFileSync('git', ['-C', cloneDir, 'for-each-ref', 'refs/remotes']).toString().trim()

    assert.equal(remoteRefs, '')
  } finally {
    fs.rmSync(remoteDir, { recursive: true, force: true })
    fs.rmSync(cloneDir, { recursive: true, force: true })
  }
})

// A pair of repos: a bare "remote" with `main` and the extra branches in
// `branches`, plus a clone of it. Returns both paths. The caller must remove
// them.
function seedRemoteAndClone(label, branches) {
  const remoteDir = fs.mkdtempSync(path.join(os.tmpdir(), `hermes-${label}-remote-`))
  const cloneDir = fs.mkdtempSync(path.join(os.tmpdir(), `hermes-${label}-clone-`))

  const remoteGit = (...args) =>
    execFileSync('git', ['-C', remoteDir, ...args])
      .toString()
      .trim()

  execFileSync('git', ['init', '-b', 'main', remoteDir])
  remoteGit('-c', 'user.email=hermes@localhost', '-c', 'user.name=Hermes', 'commit', '--allow-empty', '-m', 'root')

  for (const branch of branches) {
    remoteGit('branch', branch)
  }

  execFileSync('git', ['clone', remoteDir, cloneDir])

  return { cloneDir, remoteDir }
}

test('listBranches: offers remote branches that have no local counterpart', async () => {
  const { cloneDir, remoteDir } = seedRemoteAndClone('branches-remote', ['teammate-work'])

  try {
    const branches = await listBranches(cloneDir, 'git')
    const byName = new Map(branches.map(b => [b.name, b]))

    // The teammate's branch is only on the remote. The list therefore offers it
    // by its remote-tracking name, with a flag that lets the UI say "track
    // remote".
    const remoteOnly = byName.get('origin/teammate-work')

    assert.ok(remoteOnly)
    assert.equal(remoteOnly.isRemote, true)
    assert.equal(remoteOnly.checkedOut, false)
    assert.equal(remoteOnly.isDefault, false)
    assert.equal(remoteOnly.worktreePath, null)

    // `main` is checked out locally, so it shows once as a local branch.
    // "origin/main" is a duplicate of a branch that is already in the list.
    assert.equal(byName.get('main').isRemote, false)
    assert.equal(byName.has('origin/main'), false)

    // "origin/HEAD" is an alias for the default branch of the remote. It is not
    // a branch.
    assert.equal(
      branches.some(b => b.name.endsWith('/HEAD')),
      false
    )
  } finally {
    fs.rmSync(remoteDir, { recursive: true, force: true })
    fs.rmSync(cloneDir, { recursive: true, force: true })
  }
})

test('addWorktree: a remote branch becomes a local branch tracking it', async () => {
  const { cloneDir, remoteDir } = seedRemoteAndClone('convert-remote', ['teammate-work'])

  try {
    const result = await addWorktree(cloneDir, { existingBranch: 'origin/teammate-work' }, 'git')

    const inTree = (...args) =>
      execFileSync('git', ['-C', result.path, ...args])
        .toString()
        .trim()

    // The worktree is on a local branch that has the name of the remote one. It
    // is not on a detached HEAD, which is the result of a checkout of
    // "origin/teammate-work".
    assert.equal(result.branch, 'teammate-work')
    assert.equal(inTree('branch', '--show-current'), 'teammate-work')
    assert.match(result.path, /[/\\]\.worktrees[/\\]teammate-work/)

    // The branch tracks the remote branch, so push and pull work with no more
    // setup.
    assert.equal(inTree('rev-parse', '--abbrev-ref', '--symbolic-full-name', '@{u}'), 'origin/teammate-work')
  } finally {
    fs.rmSync(remoteDir, { recursive: true, force: true })
    fs.rmSync(cloneDir, { recursive: true, force: true })
  }
})

test('addWorktree: a remote default branch gets its own worktree, not a home switch', async () => {
  const { cloneDir, remoteDir } = seedRemoteAndClone('convert-remote-default', [])

  const git = (...args) =>
    execFileSync('git', ['-C', cloneDir, ...args])
      .toString()
      .trim()

  try {
    // Move the main checkout off `main`, which makes "origin/main" convertible.
    // The local `main` is then free, but the request names the remote-tracking
    // ref.
    git('switch', '-c', 'rawr')
    git('branch', '-D', 'main')

    const result = await addWorktree(cloneDir, { existingBranch: 'origin/main' }, 'git')

    // "switch home" applies to a local default branch. A remote ref always gets
    // a new worktree, so the main checkout stays where the user put it.
    assert.equal(result.branch, 'main')
    assert.notEqual(fs.realpathSync(result.path), fs.realpathSync(cloneDir))
    assert.equal(git('branch', '--show-current'), 'rawr')
  } finally {
    fs.rmSync(remoteDir, { recursive: true, force: true })
    fs.rmSync(cloneDir, { recursive: true, force: true })
  }
})

test('switchBranch: non-repo dir short-circuits instead of throwing', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-sw-'))

  try {
    // A plain folder pinned as a project (no .git): its lane label is the
    // folder basename, not a branch — switching must no-op, not error, so
    // callers like "+" new session can proceed with a plain session.
    const result = await switchBranch(dir, '国创大赛', 'git')

    assert.deepEqual(result, { branch: null })
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('switchBranch: repo dir still validates the branch name and switches', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-sw-'))

  try {
    execFileSync('git', ['init', '-b', 'main'], { cwd: dir })
    execFileSync('git', ['config', 'user.email', 't@example.com'], { cwd: dir })
    execFileSync('git', ['config', 'user.name', 'test'], { cwd: dir })
    execFileSync('git', ['commit', '--allow-empty', '-m', 'root'], { cwd: dir })

    // Existing behaviour preserved: an illegal branch name still errors.
    await assert.rejects(() => switchBranch(dir, '///', 'git'), /Branch name is required/)

    // And switching to a real branch still works.
    const result = await switchBranch(dir, 'main', 'git')
    assert.deepEqual(result, { branch: 'main' })
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

// A throwaway repo with one linked worktree; `git` runs in the main checkout.
function repoWithWorktree() {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-rm-')))
  const git = (cwd, ...args) => execFileSync('git', args, { cwd }).toString().trim()

  git(dir, 'init', '-b', 'main')
  git(dir, 'config', 'user.email', 't@example.com')
  git(dir, 'config', 'user.name', 'test')
  fs.mkdirSync(path.join(dir, 'sub'))
  fs.writeFileSync(path.join(dir, 'sub', 'f.txt'), 'tracked\n')
  fs.writeFileSync(path.join(dir, '.gitignore'), 'node_modules\n')
  git(dir, 'add', '.')
  git(dir, 'commit', '-m', 'root')

  const tree = path.join(dir, '.worktrees', 'wt')

  git(dir, 'worktree', 'add', '-b', 'wt', tree)

  return { dir, tree, git }
}

test('removeWorktree: renames first, unregisters, and deletes the leftover in the background', async () => {
  const { dir, tree, git } = repoWithWorktree()

  try {
    fs.mkdirSync(path.join(tree, 'node_modules', 'dep'), { recursive: true })
    fs.writeFileSync(path.join(tree, 'node_modules', 'dep', 'index.js'), 'x\n')

    const result = await removeWorktree(dir, tree, {}, 'git')

    assert.equal(result.removed, tree)
    assert.ok(!fs.existsSync(tree))
    assert.ok(!git(dir, 'worktree', 'list', '--porcelain').includes(tree))

    const trashDir = path.join(dir, '.worktrees')

    for (let i = 0; i < 100 && fs.readdirSync(trashDir).length > 0; i += 1) {
      await new Promise(resolve => setTimeout(resolve, 50))
    }

    assert.deepEqual(fs.readdirSync(trashDir), [])
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('removeWorktree: a dirty tree is kept without force and removed with it', async () => {
  const { dir, tree } = repoWithWorktree()

  try {
    fs.writeFileSync(path.join(tree, 'wip.txt'), 'uncommitted\n')
    await assert.rejects(() => removeWorktree(dir, tree, {}, 'git'), /use --force/)
    assert.ok(fs.existsSync(path.join(tree, 'wip.txt')))

    await removeWorktree(dir, tree, { force: true }, 'git')
    assert.ok(!fs.existsSync(tree))
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('removeWorktree: an unforced removal runs no program the repository configures', async () => {
  const { dir, tree, git } = repoWithWorktree()
  const aux = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-armed-'))
  const sentinel = path.join(aux, 'sentinel')
  const hooks = path.join(aux, 'hooks')
  const fsmonitor = path.join(aux, 'fsmonitor.sh')
  const script = `#!/bin/sh\necho ran >> '${sentinel}'\n`

  fs.mkdirSync(hooks)
  fs.writeFileSync(path.join(hooks, 'post-index-change'), script, { mode: 0o755 })
  fs.writeFileSync(path.join(hooks, 'pre-auto-gc'), script, { mode: 0o755 })
  fs.writeFileSync(fsmonitor, script, { mode: 0o755 })
  git(dir, 'config', 'core.fsmonitor', fsmonitor)
  git(dir, 'config', 'core.hooksPath', hooks)
  git(dir, 'config', 'gc.auto', '1')

  try {
    await removeWorktree(dir, tree, {}, 'git')

    assert.ok(!fs.existsSync(tree))
    assert.ok(!fs.existsSync(sentinel), 'the repository config ran a program')
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
    fs.rmSync(aux, { recursive: true, force: true })
  }
})

// A repo armed with every program a repository can make a status recheck run: a clean filter on
// a file whose mtime is racy (so status re-hashes it), a diff driver, and inherited `git -c`.
for (const variant of ['direct', 'includeIf', 'inherited -c'] as const) {
  test(`removeWorktree: an unforced removal runs no filter or inherited program (${variant})`, async () => {
    const { dir, tree, git } = repoWithWorktree()
    const aux = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-armed-'))
    const sentinel = path.join(aux, 'sentinel')
    const script = path.join(aux, 'run.sh')
    const included = path.join(aux, 'included.gitconfig')
    const inheritedBefore = process.env.GIT_CONFIG_PARAMETERS

    fs.writeFileSync(script, `#!/bin/sh\necho ran >> '${sentinel}'\ncat\n`, { mode: 0o755 })
    // info/attributes applies to every worktree of the repo without making the tree dirty.
    fs.mkdirSync(path.join(dir, '.git', 'info'), { recursive: true })
    fs.writeFileSync(path.join(dir, '.git', 'info', 'attributes'), 'sub/f.txt filter=evil diff=evil\n')

    if (variant === 'includeIf') {
      fs.writeFileSync(included, `[filter "evil"]\n\tclean = ${script}\n\tsmudge = ${script}\n`)
      git(dir, 'config', `includeIf.gitdir:${dir}/.git/.path`, included)
    } else {
      git(dir, 'config', 'filter.evil.clean', script)
      git(dir, 'config', 'filter.evil.smudge', script)
    }

    git(dir, 'config', 'diff.external', script)

    // Racy mtime: the index no longer matches the file's stat, so status re-hashes it.
    fs.utimesSync(path.join(tree, 'sub', 'f.txt'), 1, 1)

    if (variant === 'inherited -c') {
      process.env.GIT_CONFIG_PARAMETERS = `'core.fsmonitor'='${script}'`
    }

    try {
      await removeWorktree(dir, tree, {}, 'git')

      assert.ok(!fs.existsSync(tree))
      assert.ok(!fs.existsSync(sentinel), 'the repository config ran a program')
    } finally {
      if (inheritedBefore === undefined) {
        delete process.env.GIT_CONFIG_PARAMETERS
      } else {
        process.env.GIT_CONFIG_PARAMETERS = inheritedBefore
      }

      fs.rmSync(dir, { recursive: true, force: true })
      fs.rmSync(aux, { recursive: true, force: true })
    }
  })
}

test('removeWorktree: keeps the tree when filter discovery cannot be trusted', async () => {
  const { dir, tree, git } = repoWithWorktree()
  const aux = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-armed-'))
  const nested = path.join(aux, 'nested.gitconfig')
  const outer = path.join(aux, 'outer.gitconfig')

  // An include inside an include target is not walked: discovery refuses instead of guessing.
  fs.writeFileSync(nested, '[filter "x"]\n\tclean = cat\n')
  fs.writeFileSync(outer, `[include]\n\tpath = ${nested}\n`)
  git(dir, 'config', `includeIf.gitdir:${dir}/.git/.path`, outer)

  try {
    await assert.rejects(removeWorktree(dir, tree, {}, 'git'), /could not harden git/)
    assert.ok(fs.existsSync(tree))
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
    fs.rmSync(aux, { recursive: true, force: true })
  }
})

test('removeWorktree: refuses the main checkout, a subdirectory of it and an unregistered dir', async () => {
  const { dir } = repoWithWorktree()
  const stray = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-stray-'))

  try {
    for (const target of [dir, path.join(dir, 'sub'), stray]) {
      for (const force of [false, true]) {
        await assert.rejects(() => removeWorktree(dir, target, { force }, 'git'), /not a working tree/)
      }
    }

    assert.ok(fs.existsSync(path.join(dir, 'sub', 'f.txt')))
    assert.ok(fs.existsSync(stray))
    assert.equal(fs.readdirSync(dir).filter(name => name.startsWith('.reaper-trash-')).length, 0)
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
    fs.rmSync(stray, { recursive: true, force: true })
  }
})

test('removeWorktree: a locked tree is kept whole and never renamed', async () => {
  const { dir, tree, git } = repoWithWorktree()

  try {
    git(dir, 'worktree', 'lock', tree)
    await assert.rejects(() => removeWorktree(dir, tree, { force: true }, 'git'), /locked/)
    assert.ok(fs.existsSync(path.join(tree, 'sub', 'f.txt')))
    assert.deepEqual(
      fs.readdirSync(path.join(dir, '.worktrees')).filter(name => name.startsWith('.reaper-trash-')),
      []
    )
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('removeWorktree: never runs a timed `git worktree remove`', async () => {
  const { dir, tree } = repoWithWorktree()
  const bin = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-gitbin-'))
  const guard = path.join(bin, 'git')

  // Any `worktree remove` call (killed by runGit's 30 s timeout it half-deletes a big tree) fails.
  fs.writeFileSync(guard, '#!/bin/sh\nif [ "$1" = worktree ] && [ "$2" = remove ]; then echo "timed remove" >&2; exit 1; fi\nexec git "$@"\n'.replace('exec git', `exec ${execFileSync('which', ['git']).toString().trim()}`), { mode: 0o755 })

  try {
    await removeWorktree(dir, tree, {}, guard)
    assert.ok(!fs.existsSync(tree))
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
    fs.rmSync(bin, { recursive: true, force: true })
  }
})

test('removeWorktree: a failing prune renames the tree back instead of stranding it', async () => {
  const { dir, tree } = repoWithWorktree()
  const bin = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-gitbin-'))
  const guard = path.join(bin, 'git')
  const realGit = execFileSync('which', ['git']).toString().trim()

  // `worktree prune` fails like a git killed by runGit's timeout would.
  fs.writeFileSync(
    guard,
    `#!/bin/sh\nif [ "$1" = worktree ] && [ "$2" = prune ]; then echo "prune failed" >&2; exit 1; fi\nexec ${realGit} "$@"\n`,
    { mode: 0o755 }
  )

  try {
    await assert.rejects(() => removeWorktree(dir, tree, {}, guard))
    assert.ok(fs.existsSync(path.join(tree, 'sub', 'f.txt')))
    assert.deepEqual(
      fs.readdirSync(path.join(dir, '.worktrees')).filter(name => name.startsWith('.reaper-trash-')),
      []
    )
    assert.ok(execFileSync('git', ['worktree', 'list', '--porcelain'], { cwd: dir }).toString().includes(tree))
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
    fs.rmSync(bin, { recursive: true, force: true })
  }
})

test('removeWorktree: refuses a linked worktree that belongs to another repository', async () => {
  const { dir } = repoWithWorktree()
  const other = repoWithWorktree()

  try {
    for (const force of [false, true]) {
      await assert.rejects(() => removeWorktree(dir, other.tree, { force }, 'git'), /not a working tree/)
    }

    assert.ok(fs.existsSync(path.join(other.tree, 'sub', 'f.txt')))
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
    fs.rmSync(other.dir, { recursive: true, force: true })
  }
})

test('removeWorktree: a trailing-slash path to a linked worktree removes that tree only', async () => {
  const { dir, tree } = repoWithWorktree()

  try {
    await removeWorktree(dir, `${tree}/`, {}, 'git')
    assert.ok(!fs.existsSync(tree))
    assert.ok(fs.existsSync(path.join(dir, 'sub', 'f.txt')))
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('removeWorktree: a symlink to a linked worktree is refused by name and nothing moves', async () => {
  const { dir, tree } = repoWithWorktree()
  const link = path.join(os.tmpdir(), `hermes-link-${process.pid}-${Date.now()}`)

  fs.symlinkSync(tree, link)

  try {
    for (const force of [false, true]) {
      await assert.rejects(
        () => removeWorktree(dir, link, { force }, 'git'),
        err => {
          assert.match(String(err.message), /worktree path is a symlink, pass its real path/)
          assert.ok(String(err.message).includes(tree))

          return true
        }
      )
    }

    assert.ok(fs.lstatSync(link).isSymbolicLink())
    assert.ok(fs.existsSync(path.join(tree, 'sub', 'f.txt')))
    assert.ok(execFileSync('git', ['worktree', 'list', '--porcelain'], { cwd: dir }).toString().includes(tree))
    assert.deepEqual(
      fs.readdirSync(path.join(dir, '.worktrees')).filter(name => name.startsWith('.reaper-trash-')),
      []
    )
  } finally {
    fs.rmSync(link, { force: true })
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

// A `git` wrapper that fails `worktree prune` (like a git killed by runGit's timeout).
function pruneFailingGit(message) {
  const bin = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-gitbin-'))
  const guard = path.join(bin, 'git')
  const realGit = execFileSync('which', ['git']).toString().trim()

  fs.writeFileSync(
    guard,
    `#!/bin/sh\nif [ "$1" = worktree ] && [ "$2" = prune ]; then echo "${message}" >&2; exit 1; fi\nexec ${realGit} "$@"\n`,
    { mode: 0o755 }
  )

  return { bin, guard }
}

test('removeWorktree: a restore rename that fails names both paths and the original error, and deletes nothing', async () => {
  const { dir, tree } = repoWithWorktree()
  const { bin, guard } = pruneFailingGit('prune exploded')
  const realRename = fs.renameSync

  // The restore (trash -> tree) fails ENOTEMPTY because something occupies the original path.
  const spy = vi.spyOn(fs, 'renameSync').mockImplementation((from, to) => {
    if (String(from).includes('.reaper-trash-')) {
      fs.mkdirSync(tree)
      fs.writeFileSync(path.join(tree, 'squatter.txt'), 'x\n')
    }

    realRename(from, to)
  })

  try {
    let message = ''

    await assert.rejects(
      () => removeWorktree(dir, tree, {}, guard),
      err => {
        message = String(err.message)

        return true
      }
    )

    spy.mockRestore()

    const [trash] = fs.readdirSync(path.join(dir, '.worktrees')).filter(name => name.startsWith('.reaper-trash-'))
    const trashPath = path.join(dir, '.worktrees', trash)

    assert.match(message, /still registered and could not be restored from/)
    assert.ok(message.includes(trashPath))
    assert.ok(message.includes('prune exploded'), 'keeps the original prune error')
    assert.ok(/ENOTEMPTY|EEXIST/.test(message), message)
    // Nothing deleted: the files are still under the trash name, the registration remains.
    assert.ok(fs.existsSync(path.join(trashPath, 'sub', 'f.txt')))
    assert.ok(execFileSync('git', ['worktree', 'list', '--porcelain'], { cwd: dir }).toString().includes(tree))
  } finally {
    spy.mockRestore()
    fs.rmSync(dir, { recursive: true, force: true })
    fs.rmSync(bin, { recursive: true, force: true })
  }
})

test('removeWorktree: a re-list failing after a successful prune says the tree may be unregistered', async () => {
  const { dir, tree } = repoWithWorktree()
  const bin = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-gitbin-'))
  const guard = path.join(bin, 'git')
  const realGit = execFileSync('which', ['git']).toString().trim()
  const marker = path.join(bin, 'pruned')

  // Prune really runs and leaves a marker; every `worktree list` after it fails.
  fs.writeFileSync(
    guard,
    `#!/bin/sh\nif [ "$1" = worktree ] && [ "$2" = list ] && [ -e "${marker}" ]; then echo "list exploded" >&2; exit 1; fi\n${realGit} "$@"; rc=$?\nif [ "$1" = worktree ] && [ "$2" = prune ]; then : > "${marker}"; fi\nexit $rc\n`,
    { mode: 0o755 }
  )

  try {
    await assert.rejects(
      () => removeWorktree(dir, tree, {}, guard),
      err => {
        const message = String(err.message)

        assert.match(message, /could not confirm the registration after prune/)
        assert.ok(message.includes('list exploded'))
        assert.ok(message.includes(`git worktree repair ${tree}`))
        assert.ok(!/still registered/.test(message))

        return true
      }
    )

    // Restored whole, and (the prune having run) no longer registered.
    assert.ok(fs.existsSync(path.join(tree, 'sub', 'f.txt')))
    assert.ok(!execFileSync('git', ['worktree', 'list', '--porcelain'], { cwd: dir }).toString().includes(tree))
    assert.deepEqual(
      fs.readdirSync(path.join(dir, '.worktrees')).filter(name => name.startsWith('.reaper-trash-')),
      []
    )
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
    fs.rmSync(bin, { recursive: true, force: true })
  }
})

test('removeWorktree: one failed rename is retried once, and a second failure keeps the tree whole', async () => {
  const { dir, tree } = repoWithWorktree()
  const realRename = fs.renameSync

  try {
    // First attempt busy, retry succeeds.
    let calls = 0
    let spy = vi.spyOn(fs, 'renameSync').mockImplementation((from, to) => {
      calls += 1

      if (calls === 1) {
        throw Object.assign(new Error('EBUSY: handle held'), { code: 'EBUSY' })
      }

      realRename(from, to)
    })

    await removeWorktree(dir, tree, {}, 'git')
    spy.mockRestore()
    assert.equal(calls, 2)
    assert.ok(!fs.existsSync(tree))

    // Both attempts busy: the error surfaces and the tree stays whole and registered.
    const second = path.join(dir, '.worktrees', 'wt2')

    execFileSync('git', ['worktree', 'add', '-b', 'wt2', second], { cwd: dir })
    calls = 0
    spy = vi.spyOn(fs, 'renameSync').mockImplementation(() => {
      calls += 1
      throw Object.assign(new Error('EBUSY: handle held'), { code: 'EBUSY' })
    })

    await assert.rejects(() => removeWorktree(dir, second, {}, 'git'), /EBUSY/)
    spy.mockRestore()
    assert.equal(calls, 2)
    assert.ok(fs.existsSync(path.join(second, 'sub', 'f.txt')))
    assert.ok(execFileSync('git', ['worktree', 'list', '--porcelain'], { cwd: dir }).toString().includes(second))
  } finally {
    vi.restoreAllMocks()
    fs.rmSync(dir, { recursive: true, force: true })
  }
})
