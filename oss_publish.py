#!/usr/bin/env python3
"""oss-publish: keep open-source repos free of personal info and publish them.

Gitea stays the source of truth. A repo is published to GitHub only from CI,
only for main and v* tags, and only after the privacy check passes on every
commit that would become public.

Private configuration lives outside every repo, in $OSS_PUBLISH_HOME
(default ~/.config/oss-publish):

  denylist.tsv    name<TAB>regex, one rule per line (case-insensitive)
  identities.txt  emails allowed as author/committer/co-author
  targets.json    {"<gitea owner/repo>": {"github": "<owner/repo>", "key": "keys/<file>"}}
                  snapshot repos add "mode", "source" and "identity"
  keys/           per-repo GitHub deploy keys (write access to that repo only)
  known_hosts     pinned github.com host keys

Commands:
  check-tree [REV]        scan every file at REV (default HEAD)
  check-range BASE HEAD   scan commits BASE..HEAD (BASE may be "-" for all)
  check-worktree          scan working files as they would be exported
  export-tree [REV]       print the tree id that would be published from REV
  check-staged            pre-commit: scan the staged diff and the identity
  check-msg FILE          commit-msg: scan a commit message and lint its subject
  lint-title TEXT         check a PR title or subject against Conventional Commits
  lint-range BASE HEAD    check every non-merge subject in BASE..HEAD
  reword-public REPO [--push]  rewrite a snapshot repo's public commit messages
  install-hooks           install pre-commit and commit-msg hooks in this repo
  publish                 CI only: check and push main or a v* tag to GitHub
"""

import fnmatch
import json
import os
import re
import subprocess
import sys
import tempfile

HOME = os.path.expanduser(os.environ.get("OSS_PUBLISH_HOME", "~/.config/oss-publish"))
TRAILER_RE = re.compile(r"^\s*co-authored-by:\s*(.*?)\s*<([^>]*)>", re.I | re.M)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def die(msg, code=2):
    print("oss-publish: " + msg, file=sys.stderr)
    sys.exit(code)


def git(*args, check=True, cwd=None, env=None, binary=False):
    p = subprocess.run(
        ["git", "-c", "maintenance.auto=false", "-c", "core.quotepath=off", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
    )
    if check and p.returncode != 0:
        die("git {} failed: {}".format(" ".join(args), p.stderr.decode(errors="replace").strip()))
    return p.stdout if binary else p.stdout.decode("utf-8", errors="replace")


# ---------------------------------------------------------------- config


def load_rules():
    path = os.path.join(HOME, "denylist.tsv")
    if not os.path.exists(path):
        die(f"missing {path}; the privacy check cannot run without it")
    rules = []
    with open(path) as f:
        for n, line in enumerate(f, 1):
            line = line.rstrip("\n")
            if not line.strip() or line.startswith("#"):
                continue
            name, _, rx = line.partition("\t")
            if not rx:
                die(f"{path}:{n} needs name<TAB>regex")
            rules.append((name, re.compile(rx, re.I)))
    if not rules:
        die("denylist is empty")
    return rules


def load_identities():
    path = os.path.join(HOME, "identities.txt")
    if not os.path.exists(path):
        die(f"missing {path}")
    with open(path) as f:
        return {l.strip().lower() for l in f if l.strip() and not l.startswith("#")}


def load_ignores(root_files):
    """Optional public .oss-publish-ignore: path globs skipped by the denylist
    (for vendored third-party code). Secrets scanning still covers them."""
    text = root_files.get(".oss-publish-ignore")
    if text is None:
        return []
    return [l.strip() for l in text.splitlines() if l.strip() and not l.startswith("#")]


def ignored(path, globs):
    return any(
        fnmatch.fnmatch(path, g) or path.startswith(g.rstrip("*").rstrip("/") + "/") for g in globs
    )


# ---------------------------------------------------------------- scanning


class Report:
    def __init__(self):
        self.items = []

    def add(self, where, rule, text):
        self.items.append((where, rule, mask(text)))

    def emit(self, title):
        if not self.items:
            print(f"ok: {title}")
            return True
        print(f"BLOCKED: {title} — {len(self.items)} finding(s)", file=sys.stderr)
        for where, rule, snip in self.items[:200]:
            print(f"  {where}  [{rule}]  {snip}", file=sys.stderr)
        if len(self.items) > 200:
            print(f"  ... {len(self.items) - 200} more", file=sys.stderr)
        return False


def mask(s):
    s = s.strip()
    return (s[:2] + "…" + "*" * min(6, max(0, len(s) - 2))) if len(s) > 2 else "**"


def scan_text(report, rules, where, text):
    for i, line in enumerate(text.splitlines(), 1):
        for name, rx in rules:
            m = rx.search(line)
            if m:
                report.add(f"{where}:{i}" if where else f"line {i}", name, m.group(0))


def scan_identity(report, rules, idents, where, name, email):
    if email.lower() not in idents:
        report.add(where, "identity-not-allowed", email)
    for rname, rx in rules:
        if rx.search(name or ""):
            report.add(where, rname, name)


def scan_message(report, rules, idents, where, msg):
    scan_text(report, rules, where + " message", msg)
    for name, email in TRAILER_RE.findall(msg):
        scan_identity(report, rules, idents, where + " co-author", name, email)
    for email in EMAIL_RE.findall(msg):
        if email.lower() not in idents:
            report.add(where + " message", "email-not-allowed", email)


def is_binary(data):
    return b"\0" in data[:8192]


def scan_file(report, rules, rel, data):
    """Text line by line; in a binary, the readable runs inside it. Compiled files
    carry the paths they were built from, home folder included."""
    if not is_binary(data):
        scan_text(report, rules, rel, data.decode("utf-8", errors="replace"))
        return
    found = set()
    for run in re.findall(rb"[\x20-\x7e]{6,}", data):
        for name, rx in rules:
            m = rx.search(run.decode("ascii"))
            if m and name not in found:
                found.add(name)
                report.add(rel + " (inside the file)", name, m.group(0))


def gitleaks(args, report, label):
    try:
        with tempfile.NamedTemporaryFile(suffix=".json") as out:
            p = subprocess.run(
                [
                    "gitleaks",
                    *args,
                    "--no-banner",
                    "--redact",
                    "--exit-code",
                    "3",
                    "-f",
                    "json",
                    "-r",
                    out.name,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            if p.returncode not in (0, 3):
                die("gitleaks failed: " + p.stderr.decode(errors="replace")[-500:])
            if p.returncode == 3:
                for f in json.load(open(out.name)):
                    name = f.get("File") or ""
                    if args[0] == "dir":  # a temp copy: report the path inside the repo
                        name = os.path.relpath(os.path.realpath(name), os.path.realpath(args[1]))
                    where = "{}:{}".format(name, f.get("StartLine"))
                    if f.get("Commit"):
                        where = f["Commit"][:10] + " " + where
                    report.add(where, "secret:" + f.get("RuleID", "?"), f.get("Secret", "") or "**")
    except FileNotFoundError:
        die("gitleaks not installed (brew install gitleaks)")


EXPORT_EXCLUDE = ".oss-export-exclude"


def read_globs(text):
    return [l.strip() for l in (text or "").splitlines() if l.strip() and not l.startswith("#")]


def export_tree(rev):
    """Tree that would be published from REV: REV minus the paths listed in its
    .oss-export-exclude (and that file itself). Without the file, REV's tree."""
    excludes = read_globs(git("show", f"{rev}:{EXPORT_EXCLUDE}", check=False))
    tree = git("rev-parse", f"{rev}^{{tree}}").strip()
    if not excludes:
        return tree
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=os.path.join(tmp, "index"))
        git("read-tree", tree, env=env)
        specs = [f":(glob){g}" for g in excludes] + [EXPORT_EXCLUDE]
        git("rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", *specs, env=env)
        return git("write-tree", env=env).strip()


def check_worktree():
    """Scan the working tree as it would be exported (tracked + untracked,
    not ignored, minus export excludes). For checking edits before committing."""
    rules = load_rules()
    report = Report()
    top = git("rev-parse", "--show-toplevel").strip()
    excl = []
    if os.path.exists(os.path.join(top, EXPORT_EXCLUDE)):
        excl = read_globs(open(os.path.join(top, EXPORT_EXCLUDE)).read()) + [EXPORT_EXCLUDE]
    ign = []
    if os.path.exists(os.path.join(top, ".oss-publish-ignore")):
        ign = read_globs(open(os.path.join(top, ".oss-publish-ignore")).read())
    paths = git("ls-files", "-co", "--exclude-standard", "-z", cwd=top).split("\0")
    with tempfile.TemporaryDirectory() as tmp:
        for rel in filter(None, paths):
            full = os.path.join(top, rel)
            if ignored(rel, excl) or not os.path.lexists(full) or os.path.isdir(full):
                continue
            data = os.readlink(full).encode() if os.path.islink(full) else open(full, "rb").read()
            dst = os.path.join(tmp, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "wb") as f:
                f.write(data)
            if ignored(rel, ign):
                continue
            scan_text(report, rules, rel + " (path)", rel)
            scan_file(report, rules, rel, data)
        gitleaks(["dir", tmp], report, "worktree")
    return report.emit(f"working tree at {top} (as exported)")


def check_tree(rev="HEAD"):
    rules = load_rules()
    report = Report()
    with tempfile.TemporaryDirectory() as tmp:
        tar = git("archive", "--format=tar", export_tree(rev), binary=True)
        subprocess.run(["tar", "-x", "-C", tmp], input=tar, check=True)
        files = {}
        for dirpath, _, names in os.walk(tmp):
            for n in names:
                full = os.path.join(dirpath, n)
                rel = os.path.relpath(full, tmp)
                if os.path.islink(full):
                    data = os.readlink(full).encode()
                else:
                    with open(full, "rb") as f:
                        data = f.read()
                files[rel] = data
        root = {
            k: v.decode(errors="replace") for k, v in files.items() if k == ".oss-publish-ignore"
        }
        globs = load_ignores(root)
        for rel, data in sorted(files.items()):
            if ignored(rel, globs):
                continue
            scan_text(report, rules, rel + " (path)", rel)
            scan_file(report, rules, rel, data)
        gitleaks(["dir", tmp], report, "tree")
    return report.emit(f"tree at {rev}")


def check_range(base, head):
    rules, idents = load_rules(), load_identities()
    report = Report()
    spec = head if base in ("-", "", None) else f"{base}..{head}"
    commits = git("rev-list", "--reverse", spec).split()
    root = {}
    ign = git("show", f"{head}:.oss-publish-ignore", check=False)
    if ign:
        root[".oss-publish-ignore"] = ign
    globs = load_ignores(root)
    for c in commits:
        short = c[:10]
        meta = git("show", "-s", "--format=%an%x00%ae%x00%cn%x00%ce%x00%B", c).split("\0", 4)
        an, ae, cn, ce, body = meta
        scan_identity(report, rules, idents, short + " author", an, ae)
        scan_identity(report, rules, idents, short + " committer", cn, ce)
        scan_message(report, rules, idents, short, body)
        diff = git("show", "--root", "--format=", "--unified=0", "--no-color", "--no-ext-diff", c)
        path = None
        line_no = 0
        for line in diff.splitlines():
            if line.startswith("+++ "):
                path = line[6:] if line.startswith("+++ b/") else None
                if path and not ignored(path, globs):
                    scan_text(report, rules, short + " " + path + " (path)", path)
            elif line.startswith("@@"):
                m = re.search(r"\+(\d+)", line)
                line_no = int(m.group(1)) if m else 0
            elif line.startswith("+") and path and not ignored(path, globs):
                for name, rx in rules:
                    m = rx.search(line[1:])
                    if m:
                        report.add(f"{short} {path}:{line_no}", name, m.group(0))
                line_no += 1
    if commits:
        gitleaks(["git", ".", "--log-opts=" + spec], report, "history")
    return report.emit(f"{len(commits)} commit(s) {spec}")


def check_staged():
    rules, idents = load_rules(), load_identities()
    report = Report()
    email = git("config", "user.email", check=False).strip()
    name = git("config", "user.name", check=False).strip()
    scan_identity(report, rules, idents, "git config user", name, email)
    diff = git("diff", "--cached", "--unified=0", "--no-color", "--no-ext-diff")
    globs = load_ignores({".oss-publish-ignore": git("show", ":.oss-publish-ignore", check=False)})
    path = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else None
            if path and not ignored(path, globs):
                scan_text(report, rules, path + " (path)", path)
        elif line.startswith("+") and path and not ignored(path, globs):
            for rname, rx in rules:
                m = rx.search(line[1:])
                if m:
                    report.add(path, rname, m.group(0))
    gitleaks(["git", ".", "--pre-commit", "--staged"], report, "staged")
    ok = report.emit("staged changes")
    if not ok:
        print(
            "Move personal values to a git-ignored local file (see README), then commit again.\n"
            "Identity fix: git config user.email <an address listed in identities.txt>",
            file=sys.stderr,
        )
    return ok


def check_msg(path):
    rules, idents = load_rules(), load_identities()
    report = Report()
    with open(path) as f:
        msg = "\n".join(l for l in f.read().splitlines() if not l.startswith("#"))
    scan_message(report, rules, idents, "commit", msg)
    private_ok = report.emit("commit message")
    subject = next((l for l in msg.splitlines() if l.strip()), "")
    return lint_subjects([subject], "commit subject") and private_ok


HOOK = """#!/bin/sh
# Installed by oss-publish for this repository only (repo-local core.hooksPath).
# Runs the privacy check, then the hook this repo would otherwise have used.
%s
PREV="%s"
[ -x "$PREV/%s" ] && exec "$PREV/%s" "$@"
exit 0
"""

CHECK = """OSS="$HOME/.local/bin/oss-publish"
[ -x "$OSS" ] || { echo "oss-publish missing at $OSS; refusing to commit" >&2; exit 1; }
"$OSS" %s "$@" || exit 1"""

CHAINED = (
    "applypatch-msg",
    "pre-applypatch",
    "post-applypatch",
    "pre-commit",
    "prepare-commit-msg",
    "commit-msg",
    "post-commit",
    "pre-rebase",
    "post-checkout",
    "post-merge",
    "pre-push",
    "pre-auto-gc",
    "post-rewrite",
    "reference-transaction",
    "push-to-checkout",
)


def install_hooks():
    """Point this repo (and its worktrees) at its own hooks dir. Other repos and
    any global core.hooksPath are left untouched; existing hooks still run."""
    common = git("rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    ours = os.path.join(common, "oss-hooks")
    local = git("config", "--local", "core.hooksPath", check=False).strip()
    if local and os.path.abspath(local) != ours:
        die(f"core.hooksPath is already set for this repo ({local}); refusing to replace it")
    prev = git("config", "--global", "core.hooksPath", check=False).strip()
    prev = os.path.expanduser(prev) if prev else os.path.join(common, "hooks")
    os.makedirs(ours, exist_ok=True)
    checks = {"pre-commit": CHECK % "check-staged", "commit-msg": CHECK % "check-msg"}
    for hook in CHAINED:
        with open(os.path.join(ours, hook), "w") as f:
            f.write(HOOK % (checks.get(hook, ""), prev.rstrip("/"), hook, hook))
        os.chmod(os.path.join(ours, hook), 0o755)
    git("config", "--local", "core.hooksPath", ours)
    print(f"privacy hooks active for this repo only ({ours}); chaining to {prev}")
    return True


# ---------------------------------------------------------------- commit convention

# Conventional Commits 1.0 (https://www.conventionalcommits.org): every public
# commit subject says what kind of change it is and what it does.
TYPES = (
    "feat",
    "fix",
    "perf",
    "refactor",
    "docs",
    "test",
    "build",
    "ci",
    "chore",
    "style",
    "revert",
)
SUBJECT_RE = re.compile(r"^(?:" + "|".join(TYPES) + r")(?:\([a-z0-9][a-z0-9._/-]*\))?!?: \S")
EXEMPT_RE = re.compile(r'^(?:Merge |Revert "|fixup! |squash! |amend! )')
SUBJECT_MAX = 72
CONVENTION_HELP = (
    "Use Conventional Commits: 'type(scope): what changed', at most {} characters, no final period.\n"
    "  types: {}\n"
    "  e.g.   feat(notes): read-only Apple Notes search\n"
    "         fix(storage): answer from the last sample instead of re-scanning\n"
    "         docs(readme): show the storage tools"
).format(SUBJECT_MAX, ", ".join(TYPES))


def subject_problem(subject):
    """None when SUBJECT follows the convention, else what is wrong with it.
    Merge, revert and fixup subjects that git writes itself are allowed."""
    s = subject.strip()
    if EXEMPT_RE.match(s):
        return None
    if not SUBJECT_RE.match(s):
        return "not 'type(scope): summary'"
    if len(s) > SUBJECT_MAX:
        return f"{len(s)} characters (max {SUBJECT_MAX})"
    if s.endswith("."):
        return "ends with a period"
    return None


def lint_subjects(subjects, title):
    bad = [(s, subject_problem(s)) for s in subjects]
    bad = [(s, why) for s, why in bad if why]
    if not bad:
        print(f"ok: {title}")
        return True
    print(f"BLOCKED: {title}: {len(bad)} subject(s) break the commit convention", file=sys.stderr)
    for s, why in bad:
        print(f"  {why}: {s}", file=sys.stderr)
    print(CONVENTION_HELP, file=sys.stderr)
    return False


def lint_range(base, head):
    subjects = git("log", "--no-merges", "--format=%s", f"{base}..{head}").splitlines()
    return lint_subjects(subjects, f"commit subjects {base[:10]}..{head[:10]}")


# ---------------------------------------------------------------- publish


def remote(t):
    """GitHub URL and git environment that pushes with the target's deploy key."""
    key = os.path.join(HOME, t["key"])
    if not os.path.exists(key):
        die(f"deploy key {key} missing")
    url = t.get("url") or f"git@github.com:{t['github']}.git"  # url: tests only
    env = dict(
        os.environ,
        GIT_SSH_COMMAND=(
            "ssh -i '{}' -o IdentitiesOnly=yes -o IdentityAgent=none -o StrictHostKeyChecking=yes "
            "-o UserKnownHostsFile='{}'".format(key, os.path.join(HOME, "known_hosts"))
        ),
    )
    return url, env


def restore_tag(ref, sha):
    """actions/checkout fetches a pushed tag's commit straight into the tag ref, which
    drops an annotated tag's message (the release notes). Fetch the real tag again."""
    git("fetch", "--force", "--no-tags", "origin", f"+{ref}:{ref}", check=False)
    now = git("rev-parse", f"{ref}^{{commit}}").strip()
    if now != git("rev-parse", f"{sha}^{{commit}}").strip():
        die(f"{ref} moved to {now[:10]} since this job started; refusing to publish")


def publish():
    repo = os.environ.get("GITHUB_REPOSITORY") or os.environ.get("GITEA_REPOSITORY")
    ref = os.environ.get("GITHUB_REF") or os.environ.get("GITEA_REF")
    sha = os.environ.get("GITHUB_SHA") or os.environ.get("GITEA_SHA")
    if not (repo and ref and sha):
        die("publish runs only in Gitea Actions (repository, ref and sha are required)")
    with open(os.path.join(HOME, "targets.json")) as f:
        targets = json.load(f)
    t = targets.get(repo)
    if not t:
        die(f"{repo} is not registered in targets.json; refusing to publish")
    url, env = remote(t)

    if git("rev-parse", "--is-shallow-repository").strip() == "true":
        git("fetch", "--unshallow", "origin", check=False)
    git("fetch", "--force", url, "+refs/heads/main:refs/oss/public-main", env=env, check=False)
    if ref.startswith("refs/tags/"):
        restore_tag(ref, sha)
    if t.get("mode") == "snapshot":
        return publish_snapshot(t, url, env, ref, sha)
    public = git(
        "rev-parse", "-q", "--verify", "refs/oss/public-main^{commit}", check=False
    ).strip()

    if ref == "refs/heads/main":
        if public:
            if public == sha:
                print(f"GitHub main already at {sha[:10]}")
                return True
            if subprocess.run(["git", "merge-base", "--is-ancestor", public, sha]).returncode != 0:
                die(
                    f"GitHub main {public[:10]} is not an ancestor of {sha[:10]}; refusing to force-push. "
                    "Merge GitHub's main into Gitea first."
                )
        ok = check_range(public or "-", sha) & check_tree(sha)
        if not ok:
            die("privacy check failed; nothing was published", 1)
        git("push", url, f"{sha}:refs/heads/main", env=env)
        print("published {} to github.com/{} main".format(sha[:10], t["github"]))
        return True

    if ref.startswith("refs/tags/v"):
        tag = ref[len("refs/tags/") :]
        commit = git("rev-parse", f"{ref}^{{commit}}").strip()
        if (
            not public
            or subprocess.run(["git", "merge-base", "--is-ancestor", commit, public]).returncode
            != 0
        ):
            die(
                f"tag {tag} points at {commit[:10]}, which is not on published main yet; publish main first"
            )
        rules, idents = load_rules(), load_identities()
        report = Report()
        if git("cat-file", "-t", ref).strip() == "tag":
            raw = git("cat-file", "tag", ref)
            m = re.search(r"^tagger (.*) <([^>]*)>", raw, re.M)
            if m:
                scan_identity(report, rules, idents, tag + " tagger", m.group(1), m.group(2))
            scan_message(report, rules, idents, tag, raw.split("\n\n", 1)[-1])
        scan_text(report, rules, "tag name", tag)
        if not report.emit(f"tag {tag}"):
            die("privacy check failed; tag not published", 1)
        git("push", url, f"{ref}:{ref}", env=env)
        print("published tag {} to github.com/{}".format(tag, t["github"]))
        return True

    die(f"only refs/heads/main and refs/tags/v* are published (got {ref})")
    return None


MERGE_PR_RE = re.compile(r"^Merge pull request '(.+)' \(#\d+\) from \S+ into \S+$")
SOURCE_RE = re.compile(r"^Snapshot of private development commit ([0-9a-f]{7,40})", re.M)
MAX_CHANGES = 40


def is_ancestor(a, b):
    return subprocess.run(["git", "merge-base", "--is-ancestor", a, b]).returncode == 0


def previous_source(public, sha):
    """Private commit the last public snapshot was built from (named in its
    message), else the previous v* tag, else None (first publish)."""
    if public:
        m = SOURCE_RE.search(git("log", "-1", "--format=%B", public))
        if m:
            c = git("rev-parse", "-q", "--verify", m.group(1) + "^{commit}", check=False).strip()
            if c and is_ancestor(c, sha):
                return c
    tag = git("describe", "--tags", "--abbrev=0", "--match", "v*", sha + "^", check=False).strip()
    return git("rev-parse", tag + "^{commit}").strip() if tag else None


def change_titles(base, sha):
    """What changed since BASE, oldest first: PR titles for merged PRs, subjects
    for commits made straight on the branch, and the commits a plain merge
    brought in."""
    if not base:
        return []
    titles = []
    log = git("log", "--first-parent", "--reverse", "--format=%H%x00%P%x00%s", f"{base}..{sha}")
    for line in log.splitlines():
        h, parents, subject = line.split("\0", 2)
        parents = parents.split()
        m = MERGE_PR_RE.match(subject)
        if m:
            titles.append(m.group(1))
        elif len(parents) > 1:
            titles += git(
                "log", "--no-merges", "--reverse", "--format=%s", f"{parents[0]}..{h}"
            ).splitlines()
        else:
            titles.append(subject)
    seen = set()
    return [t for t in titles if not (t in seen or seen.add(t))]


AREA_RE = re.compile(r"^([A-Za-z][\w .&/+-]{0,30}?):\s+(\S.*)$")
FIX_RE = re.compile(r"(?i)^(fix|fixes|fixed|repair|stop|avoid|guard|harden)\b")


def conventional(title):
    """TITLE as a Conventional Commits subject. Older 'Area: what' titles become
    'feat(area): what' (fix, docs, ci or test where the words say so)."""
    title = title.strip().rstrip(".")
    if SUBJECT_RE.match(title):
        return title
    m = AREA_RE.match(title)
    area, desc = (m.group(1), m.group(2)) if m else ("", title)
    a = area.lower()
    if a in ("readme", "docs", "doc"):
        typ, scope = "docs", "readme" if a == "readme" else ""
    elif a == "ci":
        typ, scope = "ci", ""
    elif a in ("test", "tests"):
        typ, scope = "test", ""
    else:
        typ = "fix" if FIX_RE.match(desc) else "feat"
        scope = re.sub(r"[^a-z0-9]+", "-", a).strip("-")[:24].strip("-")
    return f"{typ}({scope}): {desc}" if scope else f"{typ}: {desc}"


def tag_text(tag):
    """(headline, body) of an annotated tag's message, without a leading 'vX.Y:'."""
    ref = f"refs/tags/{tag}"
    if git("cat-file", "-t", ref, check=False).strip() != "tag":
        return "", ""
    raw = git("cat-file", "tag", ref)
    text = raw.split("\n\n", 1)[1] if "\n\n" in raw else ""
    text = text.split("-----BEGIN PGP SIGNATURE-----")[0].split("-----BEGIN SSH SIGNATURE-----")[0]
    head, _, body = text.strip().partition("\n")
    version = r"(?:[A-Z][\w-]* )?v?" + re.escape(tag.lstrip("v"))
    head = re.sub("^" + version + r"\s*[:\u2014-]\s*", "", head.strip())
    return ("" if re.fullmatch(version, head) else head), body.strip()


def fit(prefix, text, suffix=""):
    """PREFIX + TEXT + SUFFIX, TEXT cut at a word to stay within SUBJECT_MAX."""
    room = SUBJECT_MAX - len(prefix) - len(suffix)
    if len(text) <= room:
        return prefix + text + suffix, False
    cut = text[: room - 1].rsplit(" ", 1)[0].rstrip(",;:.- ")
    return prefix + cut + "\u2026" + suffix, True


def snapshot_message(tag, titles, tag_head, tag_body, sha, clean):
    """Commit message for a snapshot: a Conventional Commits subject that says
    what changed, the release notes, and the list of changes since the last one.
    Text that fails the privacy check (CLEAN false) is left out."""
    titles = [t if clean(t) else "(a change whose title failed the privacy check)" for t in titles]
    if not clean(tag_head + "\n" + tag_body):
        tag_head = tag_body = ""
    named = [t for t in titles if not t.startswith("(a change whose")]
    if tag_head:
        what = tag_head
    elif named:
        what = re.sub(r"^\w+(\([^)]*\))?!?: ", "", named[-1])
        if len(titles) > 1:
            what += f" and {len(titles) - 1} more"
    else:
        what = ""
    if tag:
        subject, cut = fit(f"chore(release): {tag}" + (" \u2014 " if what else ""), what)
    elif named:
        more = f" (+{len(titles) - 1} more)" if len(titles) > 1 else ""
        typ, _, desc = conventional(named[-1]).partition(": ")
        subject, cut = fit(typ + ": ", desc, more)
    else:
        subject, cut = fit("chore(snapshot): ", f"sync {sha[:12]}")
    parts = [subject]
    if cut and tag_head:
        parts.append(tag_head)
    if tag_body:
        parts.append(tag_body)
    if titles:
        shown = titles[-MAX_CHANGES:]
        lines = ["Changes:"] + [f"- {t}" for t in shown]
        if len(titles) > len(shown):
            lines.append(f"- \u2026and {len(titles) - len(shown)} earlier")
        parts.append("\n".join(lines))
    parts.append(f"Snapshot of private development commit {sha[:12]}.")
    return "\n\n".join(parts) + "\n"


def publish_snapshot(t, url, env, ref, sha):
    """For repos whose private history can't go public (many agents, personal
    notes): publish a filtered snapshot of REF as one new commit on GitHub main.
    Runs for v* tags, and for the configured source branch on manual dispatch
    only, so merging to the source branch publishes nothing by itself."""
    source = t.get("source", "refs/heads/main")
    if not (ref.startswith("refs/tags/v") or ref == source):
        die(f"snapshot repos publish v* tags or {source} (got {ref})")
    event = os.environ.get("GITHUB_EVENT_NAME") or os.environ.get("GITEA_EVENT_NAME") or ""
    if ref == source and event != "workflow_dispatch":
        print(
            f"{ref} publishes only on manual dispatch ({event or 'unknown'} event); push a v* tag to release"
        )
        return True
    public = git(
        "rev-parse", "-q", "--verify", "refs/oss/public-main^{commit}", check=False
    ).strip()
    tree = export_tree(sha)
    if not check_tree(sha):
        die("privacy check failed; nothing was published", 1)
    tag = ref[len("refs/tags/") :] if ref.startswith("refs/tags/") else None
    if public and git("rev-parse", f"{public}^{{tree}}").strip() == tree:
        commit = public
        print("GitHub main already has this snapshot")
    else:
        ident = t.get("identity")
        if not ident:
            die('a snapshot target needs "identity": {"name", "email"} in targets.json')
        cenv = dict(
            os.environ,
            GIT_AUTHOR_NAME=ident["name"],
            GIT_AUTHOR_EMAIL=ident["email"],
            GIT_COMMITTER_NAME=ident["name"],
            GIT_COMMITTER_EMAIL=ident["email"],
        )
        rules, idents = load_rules(), load_identities()

        def clean(text):
            r = Report()
            scan_message(r, rules, idents, "", text)
            return not r.items

        head, body = tag_text(tag) if tag else ("", "")
        titles = change_titles(previous_source(public, sha), sha)
        msg = snapshot_message(tag, titles, head, body, sha, clean)
        args = ["commit-tree", tree, "-m", msg] + (["-p", public] if public else [])
        commit = git(*args, env=cenv).strip()
        rep = Report()
        scan_message(rep, rules, idents, "snapshot", msg)
        scan_identity(rep, rules, idents, "snapshot author", ident["name"], ident["email"])
        if not rep.emit("snapshot commit"):
            die("snapshot identity or message failed the check", 1)
        git("push", url, f"{commit}:refs/heads/main", env=env)
        print(f"published snapshot {commit[:10]} of {sha[:10]} to github.com/{t['github']} main")
        print("  " + msg.splitlines()[0])
    if tag:
        git("push", url, f"{commit}:refs/tags/{tag}", env=env)
        print(f"published tag {tag}")
    return True


def version_key(tag):
    return tuple(int(n) for n in re.findall(r"\d+", tag))


def reword_public(repo, push):
    """Rewrite the messages of a snapshot repo's published commits in the style
    publish_snapshot writes now. Trees, authors and dates stay; commit ids and
    tags move. Run in the source repo's checkout (it needs the private commits
    named in each message). Dry run unless PUSH."""
    with open(os.path.join(HOME, "targets.json")) as f:
        t = json.load(f).get(repo)
    if not t or t.get("mode") != "snapshot":
        die(f"{repo} is not a snapshot target in targets.json")
    url, env = remote(t)
    git(
        "fetch",
        "--force",
        "--no-tags",
        url,
        "+refs/heads/main:refs/oss/public-main",
        "+refs/tags/*:refs/oss/public-tags/*",
        env=env,
    )
    old_head = git("rev-parse", "refs/oss/public-main").strip()
    commits = git("rev-list", "--reverse", "--topo-order", old_head).split()
    tags = {}
    for line in git(
        "for-each-ref", "--format=%(refname:strip=3) %(objectname)^{}", "refs/oss/public-tags"
    ).splitlines():
        name, obj = line.split()
        tags.setdefault(git("rev-parse", obj).strip(), []).append(name)
    rules, idents = load_rules(), load_identities()

    def clean(text):
        r = Report()
        scan_message(r, rules, idents, "", text)
        return not r.items

    new_of, parent, prev_src = {}, None, None
    for c in commits:
        info = git("log", "-1", "--format=%P%x00%an%x00%ae%x00%aI%x00%cn%x00%ce%x00%cI%x00%B", c)
        parents, an, ae, ad, cn, ce, cd, body = info.split("\0", 7)
        if len(parents.split()) > 1:
            die(f"{c[:10]} is a merge; reword handles only a straight snapshot history")
        tag = max(tags.get(c, []), key=version_key, default=None)
        m = SOURCE_RE.search(body)
        src = (
            m and git("rev-parse", "-q", "--verify", m.group(1) + "^{commit}", check=False).strip()
        )
        if src:
            base = prev_src if prev_src and is_ancestor(prev_src, src) else None
            head, notes = tag_text(tag) if tag else ("", "")
            if tag and not head and parent is None:
                head = "first public release"
            msg = snapshot_message(tag, change_titles(base, src), head, notes, src, clean)
            prev_src = src
        else:
            print(f"  {c[:10]}: private commit not found here; message kept", file=sys.stderr)
            msg = body
        cenv = dict(
            os.environ,
            GIT_AUTHOR_NAME=an,
            GIT_AUTHOR_EMAIL=ae,
            GIT_AUTHOR_DATE=ad,
            GIT_COMMITTER_NAME=cn,
            GIT_COMMITTER_EMAIL=ce,
            GIT_COMMITTER_DATE=cd,
        )
        args = ["commit-tree", f"{c}^{{tree}}", "-m", msg] + (["-p", parent] if parent else [])
        parent = new_of[c] = git(*args, env=cenv).strip()
        rep = Report()
        scan_message(rep, rules, idents, c[:10], msg)
        if not rep.emit(f"message for {c[:10]}"):
            die("a rewritten message failed the privacy check; nothing was pushed", 1)
        print(
            f"{c[:8]} -> {parent[:8]}  {msg.splitlines()[0]}"
            + (f"  [{', '.join(tags[c])}]" if c in tags else "")
        )
    if (
        git("rev-parse", f"{old_head}^{{tree}}").strip()
        != git("rev-parse", f"{parent}^{{tree}}").strip()
    ):
        die("rewritten head has a different tree; refusing")
    if not push:
        print(
            f"dry run: {len(commits)} commit(s); rerun with --push to replace github.com/{t['github']} main"
        )
        return True
    git(
        "push",
        f"--force-with-lease=refs/heads/main:{old_head}",
        url,
        f"{parent}:refs/heads/main",
        env=env,
    )
    refs = [
        f"+{new_of[c]}:refs/tags/{n}" for c, names in tags.items() if c in new_of for n in names
    ]
    if refs:
        git("push", url, *refs, env=env)
    print(f"replaced github.com/{t['github']} main ({len(commits)} commits) and {len(refs)} tag(s)")
    return True


def main(argv):
    if len(argv) < 2 or argv[1] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd, args = argv[1], argv[2:]
    if cmd == "check-tree":
        ok = check_tree(args[0] if args else "HEAD")
    elif cmd == "check-range" and len(args) == 2:
        ok = check_range(*args)
    elif cmd == "check-worktree":
        ok = check_worktree()
    elif cmd == "export-tree":
        print(export_tree(args[0] if args else "HEAD"))
        ok = True
    elif cmd == "check-staged":
        ok = check_staged()
    elif cmd == "check-msg" and args:
        ok = check_msg(args[0])
    elif cmd == "lint-title" and args:
        ok = lint_subjects([" ".join(args)], "title")
    elif cmd == "lint-range" and len(args) == 2:
        ok = lint_range(*args)
    elif cmd == "reword-public" and args:
        ok = reword_public(args[0], "--push" in args[1:])
    elif cmd == "install-hooks":
        ok = install_hooks()
    elif cmd == "publish":
        ok = publish()
    else:
        die("unknown command; see --help")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
