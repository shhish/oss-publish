# oss-publish: rules for agents

The privacy gate between a private Gitea and public GitHub. `README.md` has the modes and commands.

- **A miss here publishes personal data for good.** Never loosen a check, the denylist or the allowed
  identities to make a publish pass: fix the content in the repo that failed.
- **Only CI publishes.** Never run `publish` or push to GitHub yourself, and never add a target or make a
  repo public without the owner's yes.
- **Tests:** `python3 -m unittest discover -s tests`. A new rule needs a test that leaks and one that passes.
- **Private values** live in `~/.config/oss-publish/`, never in this repo; `examples/` holds made-up ones.
  Notes for one machine go in `AGENTS.local.md`, which `.oss-export-exclude` keeps out of GitHub.
- Commit subjects and PR titles use Conventional Commits, because the public commit lists them.
