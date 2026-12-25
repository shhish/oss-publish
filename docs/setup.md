# Publishing from Gitea to GitHub

You need a Gitea with Actions turned on, and a Mac or Linux machine of your own to run the publishing jobs. The runner holds the GitHub keys, so don't share it with other people's jobs.

## 1. Private config

Everything personal lives in `~/.config/oss-publish/` (mode 700; set `OSS_PUBLISH_HOME` to move it):

| File | What it holds |
| --- | --- |
| `denylist.tsv` | Your personal terms, one `name<TAB>regex` a line, any case |
| `identities.txt` | Emails allowed as author, committer or co-author |
| `targets.json` | Which Gitea repo goes to which GitHub repo. A repo not listed is never published |
| `keys/<repo>` | One GitHub deploy key per repo |
| `known_hosts` | GitHub's SSH host keys, so nothing else can pose as GitHub |

Start from the files in [`examples/`](../examples). For `known_hosts`:

```sh
gh api meta --jq '.ssh_keys[] | "github.com " + .' > ~/.config/oss-publish/known_hosts
```

## 2. The runner

Register a [Gitea runner](https://docs.gitea.com/usage/actions/act-runner) for your user with the label `oss-publish:host`. [`examples/runner.yaml`](../examples/runner.yaml) and [`examples/local.oss-publish-runner.plist`](../examples/local.oss-publish-runner.plist) are a working config and a macOS LaunchAgent. The workflow runs `~/.local/bin/oss-publish`, so make the link from the quick start on that machine.

## 3. Each repo

1. Move personal values into git-ignored files or environment variables until `oss-publish check-tree` passes.
2. Create an empty GitHub repo and a deploy key for it:

   ```sh
   ssh-keygen -t ed25519 -N '' -f ~/.config/oss-publish/keys/my-app
   gh repo deploy-key add ~/.config/oss-publish/keys/my-app.pub -R you/my-app --allow-write
   ```

3. Add the repo to `targets.json`.
4. Copy [`templates/publish-github.yml`](../templates/publish-github.yml) to `.gitea/workflows/` and push.

**Mirror repos** publish their real history. If the old commits aren't clean, keep them on a branch that stays on Gitea and start `main` again:

```sh
git branch archive/private
git checkout --orphan public && git commit -m "feat: first public version"
git branch -M public main
git config user.email 12345+you@users.noreply.github.com
oss-publish install-hooks
```

**Snapshot repos** need `"mode": "snapshot"`, the `source` branch and the public `identity` in `targets.json`. List files that must stay private in `.oss-export-exclude`, one glob a line. Then release with an annotated tag, whose message becomes the public commit:

```sh
git tag -a v1.2.0 -m "v1.2.0: Dark mode" -m "Follows the system setting. Fixes the login loop."
git push origin v1.2.0
```

Running the workflow by hand from the source branch publishes a snapshot without a tag.

## Vendored code

Put globs in `.oss-publish-ignore` to skip the personal terms check for third-party code. The secrets scan still covers it.

## Contributions from GitHub

Merge them on Gitea, because GitHub's `main` only ever receives:

```sh
git fetch https://github.com/you/my-app pull/12/head:gh-pr-12
```

Review and merge that branch on Gitea. A mirror repo sends the commit back on the next push, a snapshot repo with the next release.
