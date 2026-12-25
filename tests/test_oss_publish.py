"""End-to-end tests for oss-publish against local bare repos standing in for GitHub.

Uses a synthetic denylist, so no personal data is needed to run them:
    python3 -m unittest discover -s tests -v
"""

import json
import os
import subprocess
import tempfile
import unittest

TOOL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "oss_publish.py")
OK_ID = ("pub", "pub@example.invalid")
LAN = ".".join(["192", "168", "1", ""])  # built here so the privacy check can scan this file


def run(*args, cwd, env=None, check=True):
    p = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise AssertionError(f"{args} failed:\n{p.stdout}\n{p.stderr}")
    return p


class Harness(unittest.TestCase):
    mode = "mirror"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.home = os.path.join(root, "home")
        os.makedirs(os.path.join(self.home, "keys"))
        with open(os.path.join(self.home, "denylist.tsv"), "w") as f:
            f.write("owner\tsecretname\nlan\t\\b192\\.168\\.\\d+\\.\\d+\\b\n")
        with open(os.path.join(self.home, "identities.txt"), "w") as f:
            f.write(OK_ID[1] + "\nnoreply@anthropic.com\n")
        open(os.path.join(self.home, "keys", "k"), "w").close()
        self.bare = os.path.join(root, "public.git")
        run("git", "init", "-q", "--bare", "-b", "main", self.bare, cwd=root)
        target = {"github": "o/Demo", "key": "keys/k", "url": self.bare}
        if self.mode == "snapshot":
            target.update(
                mode="snapshot",
                source="refs/heads/trunk",
                identity=dict(zip(("name", "email"), OK_ID)),
            )
        with open(os.path.join(self.home, "targets.json"), "w") as f:
            json.dump({"me/Demo": target}, f)
        self.repo = os.path.join(root, "repo")
        run("git", "init", "-q", "-b", "main", self.repo, cwd=root)
        self.ident(*OK_ID)

    def tearDown(self):
        self.tmp.cleanup()

    def ident(self, name, email):
        run("git", "config", "user.name", name, cwd=self.repo)
        run("git", "config", "user.email", email, cwd=self.repo)

    def commit(self, files, msg="change"):
        for path, text in files.items():
            full = os.path.join(self.repo, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w") as f:
                f.write(text)
        run("git", "add", "-A", cwd=self.repo)
        run("git", "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", msg, cwd=self.repo)
        return run("git", "rev-parse", "HEAD", cwd=self.repo).stdout.strip()

    def publish(self, ref, sha, event="push"):
        env = dict(
            os.environ,
            OSS_PUBLISH_HOME=self.home,
            GITEA_REPOSITORY="me/Demo",
            GITEA_REF=ref,
            GITEA_SHA=sha,
            GITHUB_EVENT_NAME=event,
        )
        env.pop("GITHUB_REPOSITORY", None)
        return run("python3", TOOL, "publish", cwd=self.repo, env=env, check=False)

    def public(self, ref="refs/heads/main"):
        return run(
            "git", "rev-parse", "-q", "--verify", ref, cwd=self.bare, check=False
        ).stdout.strip()


class MirrorTests(Harness):
    def test_clean_main_is_published(self):
        sha = self.commit({"README.md": "hello\n"})
        p = self.publish("refs/heads/main", sha)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.public(), sha)

    def test_personal_term_blocks_and_nothing_is_pushed(self):
        good = self.commit({"README.md": "hello\n"})
        self.publish("refs/heads/main", good)
        bad = self.commit({"notes.md": f"call secretname at {LAN}5\n"})
        p = self.publish("refs/heads/main", bad)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("BLOCKED", p.stderr)
        self.assertEqual(self.public(), good)

    def test_removed_later_still_blocks_because_history_goes_public(self):
        self.commit({"a.txt": "secretname\n"})
        sha = self.commit({"a.txt": "clean\n"})
        self.assertNotEqual(self.publish("refs/heads/main", sha).returncode, 0)
        self.assertEqual(self.public(), "")

    def test_personal_term_inside_a_compiled_file_blocks(self):
        built = os.path.join(self.repo, "build.o")
        with open(built, "wb") as f:
            f.write(b"\xcf\xfa\0\0" + b"/home/secretname/app.c" + b"\0\0")
        sha = self.commit({"README.md": "hello\n"})
        p = self.publish("refs/heads/main", sha)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("build.o (inside the file)", p.stderr)
        self.assertEqual(self.public(), "")

    def test_secret_blocks(self):
        token = (
            "ghp_" + "aB3dE6gH9jK2mN5pQ8sT1vW4yZ7bC0eF3hJ6"
        )  # built at runtime: not a literal secret
        sha = self.commit({"config.py": f'TOKEN = "{token}"\n'})
        p = self.publish("refs/heads/main", sha)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("secret:", p.stderr)

    def test_unlisted_identity_blocks(self):
        self.ident("someone", "me@private.example")
        sha = self.commit({"README.md": "hello\n"})
        p = self.publish("refs/heads/main", sha)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("identity-not-allowed", p.stderr)

    def test_coauthor_trailer_checked(self):
        sha = self.commit({"README.md": "x\n"}, "msg\n\nCo-Authored-By: Bot <bot@private.example>")
        self.assertNotEqual(self.publish("refs/heads/main", sha).returncode, 0)

    def test_tag_needs_published_commit(self):
        first = self.commit({"README.md": "1\n"})
        self.publish("refs/heads/main", first)
        second = self.commit({"README.md": "2\n"})
        run("git", "tag", "v2", second, cwd=self.repo)
        self.assertNotEqual(self.publish("refs/tags/v2", second).returncode, 0)
        run("git", "tag", "v1", first, cwd=self.repo)
        p = self.publish("refs/tags/v1", first)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.public("refs/tags/v1"), first)

    def test_diverged_public_main_is_not_overwritten(self):
        base = self.commit({"README.md": "1\n"})
        self.publish("refs/heads/main", base)
        other = os.path.join(self.tmp.name, "other")
        run("git", "clone", "-q", self.bare, other, cwd=self.tmp.name)
        run(
            "git",
            "-c",
            f"user.name={OK_ID[0]}",
            "-c",
            f"user.email={OK_ID[1]}",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "outside",
            cwd=other,
        )
        run("git", "push", "-q", "origin", "main", cwd=other)
        outside = run("git", "rev-parse", "HEAD", cwd=other).stdout.strip()
        mine = self.commit({"README.md": "2\n"})
        p = self.publish("refs/heads/main", mine)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("refusing to force-push", p.stderr)
        self.assertEqual(self.public(), outside)

    def test_other_branches_are_refused(self):
        sha = self.commit({"README.md": "1\n"})
        self.assertNotEqual(self.publish("refs/heads/feature", sha).returncode, 0)

    def test_unregistered_repo_is_refused(self):
        sha = self.commit({"README.md": "1\n"})
        env = dict(
            os.environ,
            OSS_PUBLISH_HOME=self.home,
            GITEA_REPOSITORY="me/Other",
            GITEA_REF="refs/heads/main",
            GITEA_SHA=sha,
        )
        p = run("python3", TOOL, "publish", cwd=self.repo, env=env, check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("not registered", p.stderr)


class SnapshotTests(Harness):
    mode = "snapshot"

    def setUp(self):
        super().setUp()
        run("git", "checkout", "-q", "-b", "trunk", cwd=self.repo)
        self.ident("agent", "agent@private.example")

    def test_release_notes_survive_actions_checkout(self):
        sha = self.commit({"src/app.c": "int x;\n"}, "feat(app): first change")
        gitea = os.path.join(self.tmp.name, "gitea.git")
        run("git", "init", "-q", "--bare", gitea, cwd=self.repo)
        run("git", "remote", "add", "origin", gitea, cwd=self.repo)
        run(
            "git",
            "tag",
            "-a",
            "v1.0.0",
            "-m",
            "v1.0.0: Good news",
            "-m",
            "What you get.",
            cwd=self.repo,
        )
        run(
            "git", "-c", "core.hooksPath=/dev/null", "push", "-q", "origin", "v1.0.0", cwd=self.repo
        )
        # What actions/checkout does to the tag in the job's clone:
        run("git", "fetch", "-q", "--force", "origin", f"+{sha}:refs/tags/v1.0.0", cwd=self.repo)
        kind = run("git", "cat-file", "-t", "refs/tags/v1.0.0", cwd=self.repo).stdout.strip()
        self.assertEqual(kind, "commit")
        p = self.publish("refs/tags/v1.0.0", sha)
        self.assertEqual(p.returncode, 0, p.stderr)
        message = run("git", "log", "-1", "--format=%B", "main", cwd=self.bare).stdout
        self.assertTrue(message.startswith("chore(release): v1.0.0 \u2014 Good news"), message)
        self.assertIn("What you get.", message)

    def test_snapshot_without_an_identity_publishes_nothing(self):
        path = os.path.join(self.home, "targets.json")
        with open(path) as f:
            targets = json.load(f)
        del targets["me/Demo"]["identity"]
        with open(path, "w") as f:
            json.dump(targets, f)
        sha = self.commit({"src/app.c": "int x;\n"})
        run("git", "tag", "v1.0", sha, cwd=self.repo)
        p = self.publish("refs/tags/v1.0", sha)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("identity", p.stderr)
        self.assertEqual(self.public(), "")

    def test_snapshot_strips_excluded_paths_and_history(self):
        self.commit(
            {
                "private/notes.md": "secretname\n",
                "src/app.c": "int x;\n",
                ".oss-export-exclude": "private/**\n*.log\n",
                "build.log": f"{LAN}9\n",
            },
            "agent work for secretname",
        )
        sha = self.commit({"src/app.c": "int y;\n"})
        run("git", "tag", "v1.0", sha, cwd=self.repo)
        p = self.publish("refs/tags/v1.0", sha)
        self.assertEqual(p.returncode, 0, p.stderr)
        files = run("git", "ls-tree", "-r", "--name-only", "main", cwd=self.bare).stdout.split()
        self.assertEqual(files, ["src/app.c"])
        log = (
            run("git", "log", "--format=%an <%ae>|%s", "main", cwd=self.bare)
            .stdout.strip()
            .splitlines()
        )
        self.assertEqual(log, [f"{OK_ID[0]} <{OK_ID[1]}>|chore(release): v1.0"])
        self.assertEqual(self.public("refs/tags/v1.0"), self.public())

        again = self.publish("refs/heads/trunk", sha, event="workflow_dispatch")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("already has this snapshot", again.stdout)
        sha2 = self.commit({"src/app.c": "int z;\n"}, "fix(app): use z")
        p = self.publish("refs/heads/trunk", sha2, event="workflow_dispatch")
        self.assertEqual(p.returncode, 0, p.stderr)
        n = run("git", "rev-list", "--count", "main", cwd=self.bare).stdout.strip()
        self.assertEqual(n, "2")
        self.assertEqual(self.public_subject(), "fix(app): use z")

    def public_subject(self, fmt="%s"):
        return run("git", "log", "-1", f"--format={fmt}", "main", cwd=self.bare).stdout.strip()

    def test_merge_to_source_branch_publishes_nothing(self):
        sha = self.commit({"src/app.c": "int x;\n"}, "feat(app): x")
        p = self.publish("refs/heads/trunk", sha, event="push")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("manual dispatch", p.stdout)
        self.assertEqual(self.public(), "")

    def test_release_message_says_what_changed(self):
        base = self.commit({"src/app.c": "int x;\n"}, "feat(app): first")
        run("git", "tag", "v1.0", base, cwd=self.repo)
        self.assertEqual(self.publish("refs/tags/v1.0", base).returncode, 0)
        self.commit({"src/a.c": "1\n"}, "feat(search): search by title")
        self.commit({"src/b.c": "2\n"}, "fix(app): crash on empty secretname list")
        run("git", "checkout", "-q", "-b", "topic", cwd=self.repo)
        self.commit({"src/c.c": "3\n"}, "wip")
        run("git", "checkout", "-q", "trunk", cwd=self.repo)
        run(
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "merge",
            "-q",
            "--no-ff",
            "topic",
            "-m",
            "Merge pull request 'docs(readme): show search' (#7) from topic into trunk",
            cwd=self.repo,
        )
        sha = run("git", "rev-parse", "HEAD", cwd=self.repo).stdout.strip()
        run(
            "git",
            "tag",
            "-a",
            "v1.1",
            "-m",
            "v1.1: search by title\n\nFinds items by title.",
            sha,
            cwd=self.repo,
        )
        p = self.publish("refs/tags/v1.1", sha)
        self.assertEqual(p.returncode, 0, p.stderr)
        msg = self.public_subject("%B")
        self.assertEqual(msg.splitlines()[0], "chore(release): v1.1 \u2014 search by title")
        self.assertIn("Finds items by title.", msg)
        self.assertIn("- feat(search): search by title", msg)
        self.assertIn("- docs(readme): show search", msg)
        self.assertNotIn("secretname", msg)
        self.assertIn("failed the privacy check", msg)
        self.assertNotIn("wip", msg)

    def test_snapshot_blocks_personal_term_in_published_file(self):
        sha = self.commit({".oss-export-exclude": "private/**\n", "src/app.c": "// secretname\n"})
        p = self.publish("refs/heads/trunk", sha, event="workflow_dispatch")
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.public(), "")

    def test_long_release_headline_is_cut_at_a_word(self):
        sha = self.commit({"src/app.c": "int x;\n"}, "feat(app): x")
        head = (
            "storage answers from the last sample under an hour old, re-sampling in the background"
        )
        run("git", "tag", "-a", "v2.0", "-m", head, sha, cwd=self.repo)
        self.assertEqual(self.publish("refs/tags/v2.0", sha).returncode, 0)
        subject = self.public_subject()
        self.assertLessEqual(len(subject), 72)
        self.assertTrue(subject.endswith("\u2026"), subject)
        self.assertIn(head, self.public_subject("%B"))

    def test_snapshot_refuses_other_branches(self):
        sha = self.commit({"src/app.c": "int x;\n"})
        self.assertNotEqual(self.publish("refs/heads/feature", sha).returncode, 0)


class ConventionTests(unittest.TestCase):
    def lint(self, *args, cwd=None):
        return run("python3", TOOL, *args, cwd=cwd or os.getcwd(), check=False)

    def test_titles(self):
        for good in (
            "feat(notes): read-only Apple Notes search",
            "fix: answer from the last sample",
            "feat(api)!: drop the v1 routes",
            "Merge pull request 'feat: x' (#3) from a into main",
            'Revert "feat: x"',
        ):
            self.assertEqual(self.lint("lint-title", good).returncode, 0, good)
        for bad in (
            "Apple Notes: read-only search",
            "Switchboard snapshot",
            "feat: ends with a period.",
            "Feat: wrong case",
            "feat(x): " + "y" * 70,
        ):
            p = self.lint("lint-title", bad)
            self.assertNotEqual(p.returncode, 0, bad)
            self.assertIn("type(scope): what changed", p.stderr)

    def test_commit_msg_hook_checks_the_subject(self):
        with tempfile.TemporaryDirectory() as home:
            with open(os.path.join(home, "denylist.tsv"), "w") as f:
                f.write("owner\tsecretname\n")
            open(os.path.join(home, "identities.txt"), "w").close()
            env = dict(os.environ, OSS_PUBLISH_HOME=home)
            msg = os.path.join(home, "MSG")
            for text, ok in (("# comment\nfeat(app): add x\n", True), ("Add x\n", False)):
                with open(msg, "w") as f:
                    f.write(text)
                p = run("python3", TOOL, "check-msg", msg, cwd=home, env=env, check=False)
                self.assertEqual(p.returncode == 0, ok, p.stderr)


if __name__ == "__main__":
    unittest.main()
