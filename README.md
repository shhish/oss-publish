<div align="center">

# oss-publish

**Develop in private, publish in public, and keep your personal details out of it.**

You work on a Gitea at home, with your real paths, IPs and half-finished branches.<br/>
oss-publish checks what is about to go public and pushes it to GitHub only if it's clean.

[![MIT](https://img.shields.io/badge/license-MIT-blue?style=flat-square)](LICENSE)
![Python](https://img.shields.io/badge/Python-one_file,_no_packages-3776AB?style=flat-square&logo=python&logoColor=white)
![Gitea Actions](https://img.shields.io/badge/Gitea-Actions-609926?style=flat-square&logo=gitea&logoColor=white)
![gitleaks](https://img.shields.io/badge/secrets-gitleaks-CF222E?style=flat-square)

[What it catches](#what-it-catches) · [Two ways to publish](#two-ways-to-publish) · [Quick start](#quick-start) · [Full setup](docs/setup.md)

</div>

---

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/readme/demo-dark.svg">
    <img src="docs/readme/demo-light.svg" alt="Terminal: oss-publish check-tree blocks a repository because of a LAN address, a home folder path and a GitHub token. check-range also finds a private email and a name in the commit. After the values move to the environment, check-tree passes." width="100%">
  </picture>
</p>
<p align="center"><sub>Real output on a made-up repo. Findings are masked, so CI logs don't leak them again.</sub></p>

## What it catches

| Leak | Where it looks |
| --- | --- |
| Your name, home folder, LAN addresses, host names, team IDs | File contents, file names, commit messages and tag notes |
| Your private email, or a co-author's | Author, committer, tagger and `Co-Authored-By` lines |
| API keys and tokens | [gitleaks](https://github.com/gitleaks/gitleaks), over the files and the new commits |
| Folders that should never leave | Paths listed in `.oss-export-exclude` are removed before the snapshot is made |
| Commit subjects nobody can read | [Conventional Commits](https://www.conventionalcommits.org), checked by a hook or in CI |

You write the list of personal terms, as regular expressions. It stays in `~/.config/oss-publish/`, never in a repo.

> [!WARNING]
> Pictures and other binary files aren't read. Check screenshots and EXIF data yourself.

## How it works

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/readme/how-it-works-dark.svg">
    <img src="docs/readme/how-it-works-light.svg" alt="Every push goes to a private Gitea. A push to main or a version tag starts oss-publish on your own runner, which checks for personal terms, unknown identities and secrets, and pushes to public GitHub only when all of them pass." width="100%">
  </picture>
</p>

- **The rules live on the runner.** The check is part of `publish`, and where a repo goes comes from the runner's own config, so a mistake in a workflow file can't loosen one or change the other.
- **One key per repo.** Each GitHub deploy key can write to one repo only.
- **Publishing never force-pushes.** If GitHub's `main` has moved ahead, it stops and asks you to merge that in first.

## Two ways to publish

| | Mirror | Snapshot |
| --- | --- | --- |
| **GitHub gets** | Your real `main` history | One new commit per release |
| **Good for** | A repo that was clean from the start | Years of private history, or many agents committing |
| **Publishes on** | Each push to `main`, and `v*` tags | `v*` tags |
| **Every commit must be clean** | Yes | Only the files being published |

A snapshot commit is written for readers: the headline and notes from your tag, then the list of changes since the last one.

## Quick start

The checks work in any git repo, with no Gitea and no setup in the repo:

```sh
git clone https://github.com/shhish/oss-publish && cd oss-publish
brew install gitleaks
mkdir -p ~/.local/bin ~/.config/oss-publish && chmod 700 ~/.config/oss-publish
ln -s "$PWD/oss_publish.py" ~/.local/bin/oss-publish
cp examples/denylist.tsv examples/identities.txt ~/.config/oss-publish/   # then put your own terms in

cd ~/code/my-app
~/.local/bin/oss-publish check-tree           # the files at HEAD
~/.local/bin/oss-publish check-range - HEAD   # every commit so far
~/.local/bin/oss-publish install-hooks        # check each commit from now on
```

To publish from Gitea, follow the [full setup](docs/setup.md): a runner, a deploy key and one workflow file per repo.

<details>
<summary><b>All commands</b></summary>

| Command | What it does |
| --- | --- |
| `check-tree [REV]` | Scan every file at a commit, as it would be exported |
| `check-worktree` | The same for files you haven't committed yet |
| `check-range BASE HEAD` | Scan commits, authors and messages; `-` as the base means all history |
| `install-hooks` | Check each commit in this repo; your existing hooks still run |
| `lint-title TEXT` · `lint-range BASE HEAD` | Check subjects against Conventional Commits |
| `export-tree [REV]` | Print the id of the tree that would be published |
| `reword-public REPO [--push]` | Rewrite the commit messages of a snapshot repo already on GitHub. With `--push` this replaces its history |
| `publish` | For CI |

`check-staged` and `check-msg` are what the hooks call.
</details>

<details>
<summary><b>Development</b></summary>

```sh
python3 -m unittest discover -s tests
```

The tests publish between local repos with a made-up list of terms, so they need gitleaks but no network and no personal data.
</details>

## Used by

[Switchboard](https://github.com/shhish/switchboard) and [Orb](https://github.com/shhish/orb) (snapshots), and [HomeRelay](https://github.com/shhish/HomeRelay) (mirror).

MIT licensed, see [LICENSE](LICENSE).
