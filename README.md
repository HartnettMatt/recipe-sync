# recipe-sync

A small container that keeps a folder of [Cooklang](https://cooklang.org) recipe
files in two-way sync with a GitHub repository. It runs on TrueNAS next to the
CookCLI web server, which reads and writes the same folder.

- Edits made on the website are committed and pushed to GitHub.
- Changes made on GitHub (pull requests, web edits) are written into the folder.
- Every version of every recipe stays in Git history. When it is unsure, it
  stops and alerts you rather than overwrite or delete anything.

It uses only the Python 3 standard library plus `git` and `ssh`.

## Contents

- [Setup on TrueNAS](#setup-on-truenas)
- [Settings](#settings)
- [What is synced](#what-is-synced)
- [How a sync cycle works](#how-a-sync-cycle-works)
- [Conflicts](#conflicts)
- [Safety stops and the one-time override](#safety-stops-and-the-one-time-override)
- [Alerts and health](#alerts-and-health)
- [Recovery](#recovery)
- [Security](#security)
- [Development](#development)

## Setup on TrueNAS

### 1. Make a deploy key

On any computer:

```sh
ssh-keygen -t ed25519 -N "" -C "recipe-sync" -f id_ed25519
```

In the recipe repository on GitHub, open **Settings → Deploy keys → Add deploy
key**, paste the contents of `id_ed25519.pub`, and tick **Allow write access**.

If `main` is protected by a branch protection rule or ruleset (for example one
that requires pull request reviews), the push will be refused. Add the deploy
key to the rule's **bypass list**. Without that, recipe-sync alerts you with
"GitHub refused the push".

### 2. Make three folders on the NAS

| Folder | Mounted at | Owner | Mode | Holds |
| --- | --- | --- | --- | --- |
| the recipe folder CookCLI already uses | `/recipes` | 568:568 | as CookCLI needs | the recipes |
| e.g. `/mnt/pool/apps/recipe-sync/state` | `/state` | 568:568 | `700` | Git data, status, lock |
| e.g. `/mnt/pool/apps/recipe-sync/ssh` | `/ssh` (read-only) | 568:568 | `700` | the private key |

```sh
mkdir -p /mnt/pool/apps/recipe-sync/state /mnt/pool/apps/recipe-sync/ssh
cp id_ed25519 /mnt/pool/apps/recipe-sync/ssh/
chown -R 568:568 /mnt/pool/apps/recipe-sync
chmod 700 /mnt/pool/apps/recipe-sync/state /mnt/pool/apps/recipe-sync/ssh
chmod 600 /mnt/pool/apps/recipe-sync/ssh/id_ed25519
```

ssh refuses a private key that other users can read. If the key is readable by
others, recipe-sync stops and tells you to `chmod 600` it.

CookCLI and recipe-sync should both run as 568:568 (TrueNAS's `apps` user), so
files each one writes can be replaced by the other.

### 3. Add the app

In TrueNAS: **Apps → Discover Apps → ⋮ → Install via YAML**, with:

```yaml
services:
  recipe-sync:
    image: ghcr.io/hartnettmatt/recipe-sync:1.0.0
    container_name: recipe-sync
    restart: unless-stopped
    user: "568:568"
    read_only: true
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    tmpfs: ["/tmp"]
    environment:
      REPO_URL: git@github.com:HartnettMatt/RecipeRepo.git
      BRANCH: main
      POLL_SECONDS: "60"
      QUIET_SECONDS: "60"
      ALERT_URL: https://ntfy.sh/pick-a-long-random-topic-name
    volumes:
      - /mnt/pool/apps/cookcli/recipes:/recipes
      - /mnt/pool/apps/recipe-sync/state:/state
      - /mnt/pool/apps/recipe-sync/ssh:/ssh:ro
```

Change the three host paths to yours. Images published from a private
repository are private on ghcr.io: either make the package public (**Package
settings → Change visibility**) or give TrueNAS a registry credential.

### 4. First start

On its first run (an empty `/state`) recipe-sync:

1. waits for the folder to be quiet for `QUIET_SECONDS`,
2. commits any recipe files that exist only in the folder, or differ from
   GitHub (as its own commit, merged in a normal merge commit; see
   [Conflicts](#conflicts)),
3. downloads every recipe GitHub has that the folder lacks.

A file missing from the folder is treated as "not downloaded yet", never as a
deletion. An empty folder simply gets everything from GitHub.

Watch it work with `docker logs -f recipe-sync`.

## Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `REPO_URL` | (required) | `git@github.com:OWNER/REPO.git`, `ssh://git@github.com/OWNER/REPO.git` or `ssh://git@ssh.github.com:443/OWNER/REPO.git`. HTTPS is refused. |
| `BRANCH` | `main` | Branch to sync. |
| `POLL_SECONDS` | `60` | Time between cycles. |
| `QUIET_SECONDS` | `60` | Website changes are committed once no recipe file has changed for this long. |
| `ALERT_URL` | (none) | An [ntfy](https://ntfy.sh) topic URL. Without it, alerts only go to the log. |

The paths `/recipes`, `/state`, `/ssh/id_ed25519` and
`/etc/recipe-sync/github_known_hosts` are fixed in the image. The variables
`RECIPES_DIR`, `STATE_DIR`, `SSH_KEY` and `KNOWN_HOSTS` exist only for the
tests.

## What is synced

Only these files, in either direction:

- `*.cook`, `*.menu`
- `*.jpg`, `*.jpeg`, `*.png`, `*.webp` (any letter case, so iPhone `.JPG` works)
- `config/aisle.conf`

Never synced:

- Hidden files and folders, anything starting with `.`. This covers CookCLI's
  temp files and `.shopping-list`.
- Symlinks, in the folder or in Git.
- Files over 10 MB.
- Everything else: `README.md`, `.github/`, `config/pantry.conf`, `.gif`,
  `.avif`, `.heic` and so on.

Skipped files are logged once each.

Files in the repository outside that list are never touched. recipe-sync
never commits their deletion and never writes them into the folder. A skipped
file in the folder (one that became a symlink, or grew past 10 MB) is not
treated as deleted: the version in Git stays.

Files are stored byte for byte. No line-ending or other conversion is applied
in either direction.

## How a sync cycle works

Every `POLL_SECONDS`:

1. **Look.** Scan the folder without following symlinks. If a recipe file
   changed since the last look, restart the quiet timer.
2. **Snapshot** (once the folder has been quiet for `QUIET_SECONDS`, or after
   10 minutes of constant activity). Commit what changed since the folder was
   last in sync, as **Recipe site &lt;recipe-site@localhost&gt;**. The message
   lists what was added, changed and removed, for example
   `Recipe site: add Pea Soup; change Lemon Chicken`.
3. **Fetch** GitHub's branch. If GitHub's history no longer contains what was
   synced before, stop (see [rewritten history](#github-history-was-rewritten)).
4. **Merge** if both sides moved, in Git only, never in the folder. This uses
   `git merge-tree --write-tree` (renames off) and `commit-tree`, and the
   result is cross-checked file by file. Never a rebase.
5. **Push** as a fast-forward, never forced. If GitHub moved in the meantime,
   fetch, merge and push again.
6. **Update the folder**, only after a successful push or when there was
   nothing to push. Files are changed one at a time. Each file is checked
   against the snapshot just before it is replaced or deleted; if the website
   changed it since, it is left alone and handled next cycle.

GitHub's changes keep arriving while the website is busy. Only the snapshot
waits for quiet.

How a file in the folder is replaced, so a crash or a website save at any
moment loses nothing:

1. Write the new version to a hidden temp file in the same folder and fsync it.
2. Rename the current file aside to a hidden name. The rename is atomic, so
   this captures whatever is there at that instant.
3. Check that the file moved aside is the version Git already has. If it is
   not, the website saved it a moment ago: put it back and stop.
4. Hard-link the new version into place. This fails, rather than overwrite, if
   the website saved a new file there in the meantime.
5. Remove the temp files. The only file ever removed is one whose content Git
   already holds.

A journal in `/state` records each step, so a restart after a power cut
finishes or undoes it.

If GitHub cannot be reached, website changes are still committed locally.
Retries back off from `POLL_SECONDS` up to 15 minutes, and everything is
pushed when GitHub is back.

## Conflicts

When the website and GitHub both changed the same file:

| Website | GitHub | Result |
| --- | --- | --- |
| changed | changed | The **website's whole file** is kept. |
| changed | deleted | The website's version is kept. |
| deleted | changed | **GitHub's edited version** is kept and written back to the folder. |

The result is a normal two-parent merge commit, so the other version stays in
history. An alert names the file and the commit that holds the other version.
To get it back, open that commit on GitHub, or see
[Getting an old version back](#getting-an-old-version-back).

This applies even when the two edits touched different lines of the file:
recipe-sync never combines two people's edits into a file neither of them
wrote.

## Safety stops and the one-time override

Syncing stops, the container reports unhealthy, and you get an alert when:

| Stop | Why | Clears by itself when | Override |
| --- | --- | --- | --- |
| `recipes-missing` | `/recipes` does not exist | the folder is back | not needed |
| `recipes-unreadable` | part of `/recipes` cannot be read | it can be read | not needed |
| `recipes-empty` | the folder is empty but Git has recipes (a failed mount looks like this) | recipes are back | yes |
| `mass-delete-web` | the website would delete **more than 5** synced files **and more than 20%** of them in one go | the files are back | yes |
| `mass-delete-github` | GitHub would delete that many from the folder | GitHub has them again | yes |
| `history-rewritten` | GitHub's branch was force-pushed or deleted | GitHub's history contains the synced commit again | yes: adopt the new history |
| `merge-unsure` | the merge did not come out as expected | the merge succeeds | no: see [Recovery](#recovery) |
| `ssh-setup` | the deploy key is unreadable or readable by others | fixed | not needed |
| `state-damaged` | `git fsck` failed on `/state/git` at start | after [resetting the state](#reset-the-state) | no |

The mass-deletion limits count every synced file (recipes, menus, photos and
`aisle.conf`), not just `.cook` files.

While `mass-delete-github` is active, the folder is not changed at all.
Website edits are still committed and pushed, so they are backed up, and no
deletion happens in either direction.

### Using the override

Every overridable stop has a token, shown in the alert and in the status:

```sh
docker exec recipe-sync recipe-sync status
```

If the deletion (or the new GitHub history) is really what you want:

```sh
docker exec recipe-sync recipe-sync allow-once delete-web-3f2a9c1b7d0e
```

The override allows exactly that one action once, in the next cycle. The token
is tied to the exact set of files, so a different or later mass deletion stops
again.

> **Do not use the override to "fix" an empty folder** unless you really want
> every recipe deleted from GitHub. To fill an empty folder from GitHub, see
> [The recipe folder was lost](#the-recipe-folder-was-lost).

## Alerts and health

Alerts go to `ALERT_URL` (ntfy). There is at most one alert per problem every
6 hours, and one message when the problem clears. Alerts that cannot be sent
(the internet is down) wait and are sent later. Alerts and logs name files and
commits but never include file contents or keys. Every alert is also in the
log as a line starting with `ALERT`.

`GitHub unreachable` is alerted after an hour. A host key mismatch, a refused
key, a refused push or data that fails Git's checks is alerted immediately.

The Docker `HEALTHCHECK` (`recipe-sync health`) reports **unhealthy** when:

- syncing is stopped for safety,
- no cycle has completed in 5 minutes, or
- GitHub has been unreachable for an hour.

`docker exec recipe-sync recipe-sync health` prints the reason.

## Recovery

### After a crash or power cut

Nothing to do. On restart, recipe-sync:

- removes lock files left by an interrupted `git`,
- finishes or undoes the file change that was in progress,
- checks `/state/git` with `git fsck`,
- carries on.

Commits that were not pushed yet are pushed. The lock is an `flock`, so it
never goes stale. A copy of `git` still running from before the crash keeps
the lock until it exits.

### Getting an old version back

Every version is in the repository's history on GitHub: open the file and
click **History**. From the NAS:

```sh
docker exec recipe-sync git --git-dir=/state/git log --oneline -- "Dinner/Lemon Chicken.cook"
docker exec recipe-sync git --git-dir=/state/git show COMMIT:"Dinner/Lemon Chicken.cook"
```

Copy the text into the recipe on the website. It is synced like any other edit.

recipe-sync keeps a few copies outside the branch:

- `refs/sync/kept/*`: a version the website saved twice in the instant it was
  being replaced. You get an alert when this happens.
- `refs/sync/backup/*`: the old history, kept when you adopt a rewritten
  GitHub history.

List them with:

```sh
docker exec recipe-sync git --git-dir=/state/git for-each-ref refs/sync/
```

### Reset the state

`/state` can always be rebuilt from the folder and GitHub. Use this for
`state-damaged`, `merge-unsure`, or anything that looks wrong:

```sh
docker stop recipe-sync
mv /mnt/pool/apps/recipe-sync/state /mnt/pool/apps/recipe-sync/state.old
mkdir /mnt/pool/apps/recipe-sync/state && chown 568:568 /mnt/pool/apps/recipe-sync/state
docker start recipe-sync
```

The next run is a first run, so nothing is deleted on either side:

- Files only in the folder are committed.
- Files only on GitHub are downloaded.
- Files that differ keep the website's version, with an alert per file and
  GitHub's version in history.
- Deletions that had not been pushed yet come back. Delete them again on the
  website.

Keep `state.old` until you are happy: unpushed commits and `refs/sync/kept`
copies are in it.

### The recipe folder was lost

If the folder was wiped or replaced with an empty one, recipe-sync stops with
`recipes-empty` and changes nothing. To fill it from GitHub, [reset the
state](#reset-the-state): a first run into an empty folder downloads
everything.

### GitHub history was rewritten

Someone force-pushed the branch or deleted it. recipe-sync stops and pushes
nothing. Either:

- **Put the old history back on GitHub**, for example by pushing the old
  commit named in the alert. The stop clears by itself.
- **Adopt the new history** with `allow-once`. The old local history is kept
  as `refs/sync/backup/<time>`, and the next cycle is a first run against the
  new history. Nothing in the folder is deleted: files the rewrite removed
  come back from the folder, and the website's versions win where they differ.

## Security

- `/state/git` is a bare repository private to this container. No `.git` is
  ever created in `/recipes`, and no Git command reads or writes that folder,
  so the internet-facing web server cannot change Git's hooks or config.
- Hooks are disabled (`core.hooksPath=/dev/null`). System and global Git config
  are ignored, and a fixed set of settings is forced through the environment.
  Everything fetched is checked with `fsck`. Only the `ssh` and `file`
  protocols are allowed.
- ssh uses only the deploy key, and only GitHub's published host keys (baked
  into the image, `StrictHostKeyChecking=yes`, no other known-hosts file). CI
  compares those keys with https://api.github.com/meta on every push.
- Every path in the folder is opened one component at a time, relative to the
  folder, with `O_NOFOLLOW`. A symlink or a `..` cannot redirect a read or a
  write outside it, and Git paths with hidden or `..` components are refused.
- The container runs as 568:568 with a read-only root filesystem, no
  capabilities and only `/tmp` writable.

## Development

```sh
python3 -m unittest discover -s tests -t tests -v   # needs git >= 2.40
python3 tests/soak.py --minutes 10                   # random edits on both sides
```

The tests use real Git repositories in temporary folders. A bare repository
stands in for GitHub, and a helper saves files the way CookCLI does.
`tests/test_crash.py` kills the real command at each stage of a cycle and
checks the restart. `tests/test_container.py` only runs inside the image.

Run the tests inside the image the way CI does:

```sh
docker build -t recipe-sync:test .
docker run --rm --read-only --tmpfs /tmp --user 568:568 --cap-drop ALL \
  --security-opt no-new-privileges --network none -e RECIPE_SYNC_IN_CONTAINER=1 \
  --entrypoint python3 recipe-sync:test -m unittest discover -s /app/tests -t /app/tests
```

To release, push a tag such as `v1.0.0`. CI builds the image, runs the tests
inside it, and pushes `ghcr.io/<owner>/recipe-sync:1.0.0` for linux/amd64.
