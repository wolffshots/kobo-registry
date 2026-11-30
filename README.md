# kobo-registry

A package registry for [kpm](https://github.com/wolffshots/kpm), the Kobo
e-reader package manager. [`registry.toml`](registry.toml) lists package
definitions that kpm pulls with `kpm registry` / `kpm search` / `kpm install`
/ `kpm sync`.

The registry contains **definitions only** — forge coordinates, asset names,
and uninstall recipes. The actual `KoboRoot.tgz` binaries are downloaded from
each package's own release page.

**Browse the packages at
[wolffshots.github.io/kobo-registry](https://wolffshots.github.io/kobo-registry/)** —
the site renders this repo's `registry.toml` live.

## Use

```sh
kpm registry add github.com/wolffshots/kobo-registry
kpm registry refresh
kpm search
kpm install nickelhardcover
```

## Adding a package

Add a `[packages.<id>]` table to `registry.toml` (id must be `[a-z0-9-]+`):

```toml
[packages.example]
name   = "Example"
source = "github.com/owner/repo"   # or codeberg.org/owner/repo
forge  = "github"                  # "github" | "forgejo"
asset  = "KoboRoot.tgz"            # release asset name; glob allowed

  [packages.example.uninstall]     # optional; see kpm's UNINSTALL.md
  method      = "manifest"
  purge_paths = ["/mnt/onboard/.adds/Example/**"]
```

`schema_version = 1` is required. Do not include `pin` — pins are a local
decision and are never distributed. See the
[kpm README](https://github.com/wolffshots/kpm#readme) for the full format.

## Note on visibility

This registry is **public**, so `kpm registry refresh` resolves on-device
without credentials. kpm fetches `registry.toml` over unauthenticated HTTPS and
downloads release assets via the unauthenticated forge API, so each package it
lists must *also* live in a public repo to be installable. Every package
currently listed (including kpm itself) lives in a public repo.

## Checksums for new releases

The [New release checksums](.github/workflows/new-releases.yml) workflow runs each day and on demand. It reads each `checksums` table in `registry.toml`, including the `fw6` tables, and does these steps:

1. Find the releases of the package that are newer than the newest release in the table. Drafts and prereleases are skipped.
2. Download the release asset and hash it.
3. Compare the hash with the GitHub asset digest and with a `SHA256SUMS` file of the release, if there is one. On a mismatch, add nothing and fail the run.
4. Add the new entries to `registry.toml` on the branch `chore/new-release-checksums` and open or update a pull request.

The workflow rebuilds the branch from `main` on each run. Do not push your own edits to that branch. Merge the pull request first, or make the edit on another branch.

The workflow does not run `kfw test`. kfw needs a Kobo firmware index, and kfw must not fetch firmware on a schedule or publish it. Before you merge, run the verify step on the pull request branch on a computer that has a [kfw](https://github.com/wolffshots/kfw) firmware index:

```sh
git fetch origin chore/new-release-checksums
git checkout FETCH_HEAD
python3 scripts/release_checksums.py verify --base origin/main --kfw ../kfw
```

The verify step downloads each new asset again, checks the hash in `registry.toml`, and runs `kfw test` on 4.x firmware for the main asset and on 5.x and later firmware for the `fw6` asset. It writes each report next to the download and prints the folder. It needs Python 3.11 or later, or Python 3.10 with `tomli`. Set `GH_TOKEN` to avoid the GitHub API rate limit.

The workflow adds checksums only to packages that already have a `checksums` table. Add the first entry of a table by hand. Only `forge = "github"` packages are checked. The repository setting "Allow GitHub Actions to create and approve pull requests" must be on.
