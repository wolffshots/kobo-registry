#!/usr/bin/env python3
"""Find new upstream releases for checksummed packages and check them.

update: For each checksums table in registry.toml, find releases that are
newer than the newest release in the table. Download the asset, hash it,
compare the hash with the GitHub asset digest and a SHA256SUMS file if the
release has one, and add the entry to registry.toml.

verify: For each checksums entry that is in registry.toml but not in a base
git ref, download the asset again, compare the hash with the entry, and run
"kfw test" on it when --kfw is given. kfw needs a local firmware index, so
this step runs on a curator's computer, not in CI.

Python 3.11+ standard library only (Python 3.10 needs tomli). Only forge = "github" is supported.
"""

import argparse
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10: pip install tomli
    import tomli as tomllib

API = "https://api.github.com"
SUMS_NAMES = {"sha256sums", "sha256sums.txt", "checksums.txt"}
HEX64 = re.compile(r"^[0-9a-f]{64}$")


class Table:
    """One checksums table: a package or its fw6 build."""

    def __init__(self, pkg_id, fw6, source, forge, asset, checksums):
        self.pkg_id = pkg_id
        self.fw6 = fw6
        self.source = source
        self.forge = forge
        self.asset = asset
        self.checksums = checksums

    @property
    def header(self):
        mid = ".fw6" if self.fw6 else ""
        return f"packages.{self.pkg_id}{mid}.checksums"

    @property
    def label(self):
        return f"{self.pkg_id} (fw6)" if self.fw6 else self.pkg_id

    @property
    def repo(self):
        parts = self.source.split("/")
        if len(parts) != 3 or parts[0] != "github.com":
            return None
        return f"{parts[1]}/{parts[2]}"


def load_tables(data):
    tables = []
    for pkg_id, pkg in data.get("packages", {}).items():
        if "checksums" in pkg:
            tables.append(Table(pkg_id, False, pkg["source"], pkg.get("forge", ""),
                                pkg["asset"], pkg["checksums"]))
        fw6 = pkg.get("fw6", {})
        if "checksums" in fw6:
            tables.append(Table(pkg_id, True, fw6.get("source", pkg["source"]),
                                fw6.get("forge", pkg.get("forge", "")),
                                fw6.get("asset", pkg["asset"]), fw6["checksums"]))
    return tables


def norm_tag(tag):
    # kpm treats one leading "v" as equal.
    return tag[1:] if tag.startswith("v") else tag


def token_headers():
    headers = {"User-Agent": "kobo-registry-checksums"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def get_json(url):
    req = urllib.request.Request(url, headers={**token_headers(),
                                               "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def download(url, path=None):
    """Download url. Return (sha256 hex, bytes or None)."""
    headers = token_headers()
    # Do not send the token to the asset CDN after the redirect.
    headers.pop("Authorization", None)
    req = urllib.request.Request(url, headers=headers)
    h = hashlib.sha256()
    chunks = [] if path is None else None
    out = open(path, "wb") if path else None
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            while True:
                chunk = resp.read(1 << 16)
                if not chunk:
                    break
                h.update(chunk)
                if out:
                    out.write(chunk)
                else:
                    chunks.append(chunk)
    finally:
        if out:
            out.close()
    return h.hexdigest(), (b"".join(chunks) if chunks is not None else None)


def list_releases(repo):
    releases = []
    for page in range(1, 4):
        batch = get_json(f"{API}/repos/{repo}/releases?per_page=100&page={page}")
        releases.extend(batch)
        if len(batch) < 100:
            break
    return releases


def match_asset(release, pattern):
    hits = [a for a in release.get("assets", []) if fnmatch.fnmatchcase(a["name"], pattern)]
    return hits


def sums_entry(release, asset_name):
    """Return the hash a SHA256SUMS file of the release gives for asset_name."""
    for a in release.get("assets", []):
        if a["name"].lower() not in SUMS_NAMES:
            continue
        _, body = download(a["browser_download_url"])
        for line in body.decode("utf-8", "replace").splitlines():
            parts = line.split()
            if len(parts) != 2:
                continue
            name = parts[1].lstrip("*")
            if name.startswith("./"):
                name = name[2:]
            if name == asset_name:
                return parts[0].lower(), a["name"]
    return None, None


def insert_entry(text, header, tag, digest):
    """Add '"tag" = "digest"' after the last entry of the [header] table."""
    lines = text.split("\n")
    head_re = re.compile(r"^\s*\[" + re.escape(header) + r"\]\s*$")
    entry_re = re.compile(r'^(\s*)"[^"]+"\s*=\s*"[0-9a-f]{64}"\s*$')
    start = next((i for i, l in enumerate(lines) if head_re.match(l)), None)
    if start is None:
        raise ValueError(f"no [{header}] line in registry.toml")
    last = None
    indent = None
    for i in range(start + 1, len(lines)):
        m = entry_re.match(lines[i])
        if m:
            last, indent = i, m.group(1)
        elif lines[i].strip() and not lines[i].strip().startswith("#"):
            break
    if last is None:
        raise ValueError(f"[{header}] has no entry to follow")
    lines.insert(last + 1, f'{indent}"{tag}" = "{digest}"')
    return "\n".join(lines)


def cmd_update(args):
    with open(args.registry, "rb") as f:
        data = tomllib.load(f)
    with open(args.registry, encoding="utf-8") as f:
        text = f.read()

    added, notes, problems = [], [], []
    cache = {}
    for t in load_tables(data):
        if args.only and t.pkg_id not in args.only:
            continue
        if t.forge != "github" or t.repo is None:
            notes.append(f"{t.label}: forge {t.forge!r} is not supported, skipped.")
            continue
        try:
            if t.repo not in cache:
                cache[t.repo] = list_releases(t.repo)
        except urllib.error.HTTPError as e:
            problems.append(f"{t.label}: cannot list releases of {t.repo}: HTTP {e.code}.")
            continue
        releases = [r for r in cache[t.repo] if not r["draft"] and not r["prerelease"]]
        known = {norm_tag(k) for k in t.checksums}
        dates = [r["published_at"] for r in releases if norm_tag(r["tag_name"]) in known]
        if not dates:
            problems.append(f"{t.label}: no release of {t.repo} matches a checksummed tag.")
            continue
        newest = max(dates)
        new = [r for r in releases
               if r["published_at"] > newest and norm_tag(r["tag_name"]) not in known]
        for r in sorted(new, key=lambda r: r["published_at"]):
            tag = r["tag_name"]
            hits = match_asset(r, t.asset)
            if not hits:
                notes.append(f"{t.label} {tag}: no asset matches {t.asset!r}, skipped.")
                continue
            if len(hits) > 1:
                problems.append(f"{t.label} {tag}: {len(hits)} assets match {t.asset!r}.")
                continue
            asset = hits[0]
            digest, _ = download(asset["browser_download_url"], os.devnull)
            checks = []
            gh = (asset.get("digest") or "").removeprefix("sha256:").lower()
            if gh:
                if gh != digest:
                    problems.append(f"{t.label} {tag}: download hash {digest} does not "
                                    f"match the GitHub digest {gh}. Not added.")
                    continue
                checks.append("GitHub digest")
            sums, sums_name = sums_entry(r, asset["name"])
            if sums:
                if sums != digest:
                    problems.append(f"{t.label} {tag}: download hash {digest} does not "
                                    f"match {sums_name} ({sums}). Not added.")
                    continue
                checks.append(sums_name)
            text = insert_entry(text, t.header, tag, digest)
            added.append({"table": t.label, "tag": tag, "asset": asset["name"],
                          "url": asset["browser_download_url"], "sha256": digest,
                          "checks": checks, "release": r["html_url"]})

    if added:
        with open(args.registry, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        # The edited file must still parse and hold each new entry.
        with open(args.registry, "rb") as f:
            check = {(t.label, k): v for t in load_tables(tomllib.load(f))
                     for k, v in t.checksums.items()}
        for a in added:
            if check.get((a["table"], a["tag"])) != a["sha256"]:
                raise SystemExit(f"internal error: {a['table']} {a['tag']} not in the edited file")

    summary = render_summary(added, notes, problems)
    print(summary)
    if args.summary:
        with open(args.summary, "w", encoding="utf-8") as f:
            f.write(summary)
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"added={len(added)}\nproblems={len(problems)}\n")
            title = ", ".join(f"{a['table']} {a['tag']}" for a in added)
            f.write(f"title={title}\n")
    return 0


def render_summary(added, notes, problems):
    out = ["## New release checksums", ""]
    if added:
        out += ["| Package | Tag | Asset | sha256 | Also matches |", "|---|---|---|---|---|"]
        for a in added:
            also = ", ".join(a["checks"]) or "nothing (no digest, no SHA256SUMS)"
            out.append(f"| {a['table']} | [{a['tag']}]({a['release']}) | "
                       f"[{a['asset']}]({a['url']}) | `{a['sha256']}` | {also} |")
    else:
        out.append("No new release.")
    if problems:
        out += ["", "### Problems", ""] + [f"- {p}" for p in problems]
    if notes:
        out += ["", "### Notes", ""] + [f"- {n}" for n in notes]
    out += ["", "A checksum is a statement of the curator. Before you merge, run "
            "`kfw test` on each asset on a computer with a firmware index:", "",
            "```sh", "python3 scripts/release_checksums.py verify --base origin/main "
            "--kfw ../kfw", "```", ""]
    return "\n".join(out)


def firmware_lines(kfw_dir):
    """Map fw6 (bool) to the indexed firmware versions kpm uses that table on.

    kpm uses the main asset on 4.x and the [fw6] asset on 5.x and later
    (Qt 6). A 4.x KoboRoot.tgz fails on 6.x by design, so test each asset
    only on its own line.
    """
    lines = {False: [], True: []}
    root = os.path.join(kfw_dir, "firmware")
    for name in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        if not os.path.isfile(os.path.join(root, name, "libs.json.gz")):
            continue
        major = name.split(".")[0]
        if major.isdigit():
            lines[int(major) >= 5].append(name)
    return lines


def cmd_verify(args):
    with open(args.registry, "rb") as f:
        head = load_tables(tomllib.load(f))
    base_text = subprocess.run(["git", "show", f"{args.base}:{args.registry}"],
                               check=True, capture_output=True).stdout
    base = {(t.label, k) for t in load_tables(tomllib.loads(base_text.decode()))
            for k in t.checksums}

    kfw_bin = os.path.abspath(args.kfw_bin) if args.kfw_bin else None
    if args.kfw and not kfw_bin:
        for name in ("kfw", "kfw.exe"):
            cand = os.path.join(args.kfw, name)
            if os.path.isfile(cand):
                kfw_bin = os.path.abspath(cand)
        if kfw_bin is None:
            raise SystemExit(f"no kfw binary in {args.kfw}")

    fw_lines = firmware_lines(args.kfw) if kfw_bin else {}

    failed = 0
    count = 0
    work = args.keep or tempfile.mkdtemp(prefix="registry-verify-")
    for t in head:
        for tag, want in t.checksums.items():
            if (t.label, tag) in base:
                continue
            count += 1
            if t.forge != "github" or t.repo is None:
                print(f"SKIP {t.label} {tag}: forge {t.forge!r} is not supported")
                continue
            r = get_json(f"{API}/repos/{t.repo}/releases/tags/{tag}")
            hits = match_asset(r, t.asset)
            if len(hits) != 1:
                print(f"FAIL {t.label} {tag}: {len(hits)} assets match {t.asset!r}")
                failed += 1
                continue
            folder = os.path.join(work, f"{t.pkg_id}{'-fw6' if t.fw6 else ''}-{tag}")
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, hits[0]["name"])
            got, _ = download(hits[0]["browser_download_url"], path)
            if got != want:
                print(f"FAIL {t.label} {tag}: registry has {want}, download is {got}")
                failed += 1
                continue
            print(f"OK   {t.label} {tag}: sha256 matches ({path})")
            if not kfw_bin:
                continue
            if not path.endswith(".tgz"):
                print(f"SKIP {t.label} {tag}: kfw test reads a .tgz only")
                continue
            fws = fw_lines.get(t.fw6, [])
            if not fws:
                line = "5.x or later" if t.fw6 else "4.x"
                print(f"SKIP {t.label} {tag}: no {line} firmware index in {args.kfw}")
                continue
            report = os.path.join(folder, "kfw-test.md")
            res = subprocess.run([kfw_bin, "test", "-fw", ",".join(fws), "-out", report,
                                  os.path.abspath(path)], cwd=args.kfw)
            state = "OK  " if res.returncode == 0 else "FAIL"
            print(f"{state} {t.label} {tag}: kfw test exit {res.returncode} ({report})")
            if res.returncode != 0:
                failed += 1
    if count == 0:
        print(f"No checksums entry is new since {args.base}.")
    return 1 if failed else 0


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--registry", default="registry.toml")
    sub = p.add_subparsers(dest="cmd", required=True)
    u = sub.add_parser("update", help="add checksums for new upstream releases")
    u.add_argument("--summary", help="write a Markdown summary to this file")
    u.add_argument("--only", nargs="+", help="package ids to check")
    v = sub.add_parser("verify", help="check new entries against a base ref")
    v.add_argument("--base", default="origin/main", help="git ref to compare with")
    v.add_argument("--kfw", help="kfw folder: run kfw test on each new asset")
    v.add_argument("--kfw-bin", help="kfw binary (default: kfw or kfw.exe in --kfw)")
    v.add_argument("--keep", help="folder for the downloads (default: a temp folder)")
    args = p.parse_args()
    return cmd_update(args) if args.cmd == "update" else cmd_verify(args)


if __name__ == "__main__":
    sys.exit(main())
