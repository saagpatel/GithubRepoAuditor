"""Which files are read, and which are left alone."""
from __future__ import annotations

import os
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from support import ToolTestCase, new_folder
from walk import SKIP_DIRS, admit, is_secret_folder, iter_files, may_hold_secrets, read_text


class WalkTests(ToolTestCase):
    def test_files_that_may_hold_secrets_are_never_opened(self):
        root = new_folder()
        secret = (
            ".envrc.local", "secrets.sh", "secrets.local.sh", "secrets.prod.sh", "api_key.sh", "aws_credentials.sh", "prod.env.local", "app.env.production", "app.env.development.local", "app.env.qa", ".dev.vars", ".dev.vars.staging", ".env-local", ".env_local", "Copy of credentials.json", "copy of .env", ".npmrc.local", "aws_credentials", "secrets.properties", "secrets.jsonc", "credentials.csv", ".token", ".env", ".env.local", ".ENV", "prod.env", ".envrc", ".npmrc", ".pypirc", ".netrc", "id_rsa", "id_ed25519_work", "server.pem", "a.KEY", "credentials.json", "google-credentials.json", "client_secret.json", "secrets.yaml", "service-account.json", "service_account.prod.json", "credentials", ".git-credentials", "auth.json", ".yarnrc.yml", ".yarnrc", "id_ed25519.bak", "id_rsa.old", "a.pem.bak", ".env.bak", "x.key.old", "api_key.txt", "access-token.json", "passwords.txt", "x-firebase-adminsdk-1.json", "a.ovpn", "prod.tfvars", "terraform.tfvars.json", "prod.auto.tfvars.json", "a.tfvars.json.bak", "terraform.tfstate", "kubeconfig", ".ssh/config", ".aws/x.txt", "secrets/a.md",
        )
        plain = ("get-token.sh", "rotate-secrets.sh", "app.env.products", "app.env.device", ".envrc.example", "vite.env.ts", "app.env.example", ".dev.vars.example", ".env-sample", "env", "tokens.py", "secret_santa.py", "Copy of README.md", ".env.example", ".env.sample", ".env.dist", "tokens.md", "api-keys.md", "tokenizer.json", "environment.md", "secret-scanning.md", "credentials.md", "keys.md", "src/credentials.py", "secretary.json", "README.md", "README.md.bak", "author.json", "id_card.md")
        for name in (*secret, *plain):
            (root / name).parent.mkdir(exist_ok=True)
            (root / name).write_text("uvx a")
        self.assertEqual({p.relative_to(root).as_posix() for p in iter_files(root, SKIP_DIRS)}, set(plain))
        for name in ("allowlist.private.json", "Secrets/b.md", ".SSH/c"):
            (root / name).parent.mkdir(exist_ok=True)
            (root / name).write_text("uvx a")
        self.assertEqual({p.relative_to(root).as_posix() for p in iter_files(root, SKIP_DIRS)}, set(plain))
        outside = new_folder()
        (outside / "x.md").write_text("uvx a")
        (root / "file.md").symlink_to(outside / "x.md")
        (root / "folder").symlink_to(outside)
        for name in ("allowlist.private.json", "Secrets", "Secrets/b.md", ".ssh/config", ".SSH/c", "file.md", "folder"):
            unread = []
            self.assertEqual((list(iter_files(root / name, SKIP_DIRS, unread)), len(unread)), ([], 1), name)
        unread = []
        self.assertEqual(list(iter_files(root / ".env", SKIP_DIRS, unread)), [])
        self.assertEqual([(Path(p).name, why) for p, why in unread], [(".env", "may hold secrets, so it is not opened")])

    def test_links_on_the_way(self):
        home = new_folder()
        outside, repo = home / "outside", home / "repo"
        for folder in (outside / "in", outside / ".ssh", repo / ".git"):
            folder.mkdir(parents=True)
        for path in (outside / "in/a.md", outside / ".ssh/a.md", repo / "b.md"):
            path.write_text("uvx a")
        (repo / "alias").symlink_to(outside)
        (home / "keys").symlink_to(outside / ".ssh")
        (home / "link").symlink_to(repo)
        for path in (repo / "alias/in/a.md", repo / "alias/in", home / "keys/a.md"):
            unread: list = []
            self.assertEqual((list(iter_files(path, SKIP_DIRS, unread)), len(unread)), ([], 1), path)
        self.assertEqual(admit(home / "link"), (repo, ""))  # a repo may be named by a link to it
        self.assertEqual([p.name for p in iter_files(home / "link/b.md", SKIP_DIRS)], ["b.md"])
        self.assertIsNone(read_text(repo / "alias/in") or read_text(home / "link"))

    def test_copies_of_secret_folders(self):
        root = new_folder()
        secret = (".docker.bak", ".ssh.old", ".aws copy", "Copy of .kube", "secrets (1)", ".SSH~", "secrets-copy")
        for name in (*secret, "docker", "docs", "secretary", ".github"):
            (root / name).mkdir()
            (root / name / "config.json").write_text("uvx a")
        self.assertEqual({p.parent.name for p in iter_files(root, SKIP_DIRS)}, {"docker", "docs", "secretary", ".github"})
        for name in secret:
            unread: list = []
            self.assertEqual((list(iter_files(root / name / "config.json", SKIP_DIRS, unread)), len(unread)), ([], 1), name)

    def test_a_path_that_goes_up_from_a_link(self):
        home = new_folder()
        for folder in ("project/repo/.git", "project/repo/docs/in", "else/a/b"):
            (home / folder).mkdir(parents=True)
        for file in ("else/README.md", "else/a/README.md", "project/README.md", "project/repo/README.md"):
            (home / file).write_text("uvx a")
        repo = home / "project/repo"
        (repo / "link").symlink_to(home / "else/a/b")
        for path in ("link/../../README.md", "link/../README.md", "docs/../link/../../README.md", "link/.."):
            unread: list = []
            self.assertEqual((list(iter_files(repo / path, SKIP_DIRS, unread)), len(unread)), ([], 1), path)
        for path in ("docs/../README.md", "docs/in/../../README.md", "../repo/README.md"):
            self.assertEqual(list(iter_files(repo / path, SKIP_DIRS)), [repo / "README.md"], path)

    def test_private_allowlists_of_every_name(self):
        root = new_folder()
        for name in ("allowlist.private.json", "allowlist.private.local.json", "allowlist.PRIVATE-team.json", "allowlist.private", "allowlist.private.json.txt"):
            (root / name).write_text("uvx a")
            self.assertIsNone(read_text(root / name), name)
        self.assertEqual(list(iter_files(root, SKIP_DIRS)), [])

    def test_backups_with_a_date(self):
        root = new_folder()
        for name in ("credentials.json.bak-2026-01-01", "server.pem.bak_20260101", "server.pem-2026-01-01T10:20:30Z", "server.key.2026.01.01", "id_rsa-20260101", ".netrc_old", "x.pem.bak.1", ".npmrc-backup"):
            (root / name).write_text("uvx a")
        for name in (".ssh.bak-2026-01-01", ".aws-20260101"):
            (root / name).mkdir()
            (root / name / "config.md").write_text("uvx a")
        plain = {"README.md.bak-2026-01-01", "notes-2026-01-01.md", "2026-01-01.md", "v1.2.md", "release-2.0.json"}
        for name in plain:
            (root / name).write_text("uvx a")
        self.assertEqual({p.name for p in iter_files(root, SKIP_DIRS)}, plain)

    def test_very_many_folders_in_each_other(self):
        root = new_folder()
        (root / "a/b").mkdir(parents=True)
        (root / "a" / "/".join("d" * 160)).mkdir(parents=True)
        (root / "a" / "/".join("d" * 160) / "x.md").write_text("uvx a")
        (root / "a" / "/".join("d" * 100) / "y.md").write_text("uvx a")
        (root / "z").mkdir()
        (root / "z/z.md").write_text("uvx a")
        unread: list = []
        self.assertEqual([p.name for p in iter_files(root, SKIP_DIRS, unread)], ["y.md", "z.md"])
        self.assertEqual([why for _, why in unread], ["is more than 150 folders deep"])

    def test_what_cannot_be_reached(self):
        root = new_folder()
        (root / "loop").symlink_to("loop")
        (root / "shut").mkdir()
        for path in (root / "loop/a.md", root / "loop"):
            unread: list = []
            self.assertEqual(([t for p in iter_files(path, SKIP_DIRS, unread) if (t := read_text(p, unread))], len(unread)), ([], 1), path)
        with unittest.mock.patch.object(Path, "resolve", side_effect=PermissionError(13, "Permission denied")):
            self.assertEqual(admit(root / "shut/a"), (None, "cannot be reached: Permission denied"))
        with unittest.mock.patch.object(Path, "is_dir", side_effect=PermissionError(13, "Permission denied")):
            self.assertEqual(admit(root / "shut/.env"), (None, "cannot be reached: Permission denied"))

    def test_a_path_that_goes_up(self):
        repo = new_folder() / "repo"
        for folder in (".git", "docs"):
            (repo / folder).mkdir(parents=True)
        (repo / "b.md").write_text("uvx a")
        for path in (repo / "docs/..", repo / "docs/../b.md"):
            self.assertEqual(([p.name for p in iter_files(path, SKIP_DIRS) if p.suffix], admit(path)[1]), (["b.md"], ""), path)

    def test_wide_encodings(self):
        path = new_folder() / "a.md"
        for codec in ("utf-16", "utf-16-le", "utf-16-be", "utf-32"):
            path.write_bytes("pip install mcp-audit\n".encode(codec))
            self.assertEqual(read_text(path), "pip install mcp-audit\n", codec)
        for codec in ("utf-16-le", "utf-16-be"):  # no mark at the start, and a dash that is no ASCII letter
            path.write_bytes("pip install x \u2014 now\n".encode(codec))
            self.assertEqual(read_text(path), "pip install x \u2014 now\n", codec)
        path.write_bytes(bytes(range(256)) * 20)
        self.assertIsNone(read_text(path))

    def test_a_byte_order_mark_is_not_text(self):
        path = new_folder() / "a.md"
        path.write_bytes(b"\xef\xbb\xbf```sh\nuvx a\n```\n")
        self.assertEqual(read_text(path), "```sh\nuvx a\n```\n")

    def test_a_named_pipe_is_not_waited_for(self):
        root, unread = new_folder(), []
        os.mkfifo(root / "a.md")
        self.assertEqual([read_text(p, unread) for p in iter_files(root, SKIP_DIRS)], [None])
        self.assertEqual([why for _, why in unread], ["not a regular file"])

    def test_copies_of_secret_files(self):
        for name in (".env", ".npmrc", "id_ed25519", "allowlist.private.json", "server.pem", "credentials.json"):
            for copy in ("{}~", "{}.~1~", "{}.bak", "{}.bak~", "{}.old.bak", "{}.bak2", "{}.orig", ".{}.swp", ".{}.swo", "#{}#", "{}.1", "{} copy", "{} copy 2", "{}.save", "{}-copy", "{}.backup~"):
                self.assertTrue(may_hold_secrets(Path(copy.format(name))), copy.format(name))
        for name in ("allowlist.private copy.json", "allowlist.private (1).json", "allowlist.private 2.json", "allowlist.private copy 3.json", "credentials copy.json", "credentials (2).json", "credentials-copy.json", "server copy.pem", "id_rsa (1)", "prod copy.env", ".env (1)", "credentials copy.json.bak", "secrets.old.yaml"):
            self.assertTrue(may_hold_secrets(Path(name)), name)
        for name in ("notes copy.md", "README (1).md", "data 2.json", "config copy.json", "copy.json", "README.md~", "notes.bak", "#a.md#", "page 2.md", "v1.2", "a~b.md", "~", "#", ".bak", "1"):
            self.assertFalse(may_hold_secrets(Path(name)), name)

    def test_what_is_swapped_during_the_check(self):
        """Whenever the swap happens, a path outside is never given, or it is refused by its name."""
        real = Path.resolve
        for when in range(1, 5):
            home = new_folder()
            (home / "repo/.git").mkdir(parents=True)
            (home / "out").mkdir()
            for name in ("out/.env", "out/b.md", "repo/a.md", "plain.md"):
                (home / name).write_text("x")
            for start, target in (("repo/a.md", "out/.env"), ("repo/a.md", "out/b.md"), ("plain.md", "out/.env")):
                place, calls = home / start, []

                def resolve(path, *args, place=place, target=target, calls=calls, when=when, **more):
                    calls.append(path)
                    if len(calls) == when:
                        place.unlink()
                        place.symlink_to(home / target)
                    return real(path, *args, **more)

                with unittest.mock.patch.object(Path, "resolve", resolve):
                    found = list(iter_files(place, SKIP_DIRS))
                self.assertIn(found, ([], [home / start]), (when, start, target))
                for one in found:
                    self.assertIn(read_text(one), (None, "x"))
                    self.assertTrue(one.is_symlink() is False or read_text(one) is None)
                place.unlink()
                place.write_text("x")

    def test_names_of_a_desktop_for_a_copy(self):
        for mark in (" (copy)", " (copy 2)", " (another copy)", " (3rd copy)", "(1)", " copy 3", " - Copy", " - Copy (2)"):
            for stem, ending in (("credentials", ".json"), (".env", ""), ("server.pem", ""), ("allowlist.private", ".json"), ("server", ".pem")):
                self.assertTrue(may_hold_secrets(Path(f"{stem}{mark}{ending}")), (stem, mark, ending))
            for stem, ending in (("README", ".md"), ("config", ".json")):
                self.assertFalse(may_hold_secrets(Path(f"{stem}{mark}{ending}")), (stem, mark, ending))
            self.assertTrue(is_secret_folder(f".ssh{mark}"))

    def test_a_secret_folder_that_turns_into_a_file(self):
        root = new_folder()
        (root / ".env").mkdir()
        real, _ = admit(root / ".env")
        (root / ".env").rmdir()
        (root / ".env").write_text("uvx a")
        with unittest.mock.patch("walk.admit", return_value=(real, "")):
            unread: list = []
            self.assertEqual((list(iter_files(root / ".env", SKIP_DIRS, unread)), len(unread)), ([], 1))
        unread = []
        self.assertIsNone(read_text(root / ".env", unread))
        self.assertEqual(unread, [(str(root / ".env"), "may hold secrets, so it is not opened")])

    def test_a_folder_swapped_right_before_it_is_listed(self):
        for name in ("", "a", "a/b"):
            home, listed = new_folder(), []
            root, outside = home / "repo", home / "outside"
            for place in (root, outside):
                (place / "a/b").mkdir(parents=True)
                (place / "a/b" / f"{place.name}.md").write_text("uvx a")
            real = os.open

            def swap(path, flags, *args, root=root, outside=outside, name=name, real=real, **more):
                if path == (root / name).name and not listed:
                    listed.append(path)
                    (root / name).rename(root.parent / "old")
                    (root / name).symlink_to(outside / name)
                return real(path, flags, *args, **more)

            unread: list = []
            with unittest.mock.patch("walk.os.open", swap):
                found = list(iter_files(root, SKIP_DIRS, unread))
            self.assertEqual((found, len(listed), len(unread)), ([], 1, 1), name)

    def test_what_cannot_be_looked_at(self):
        root = new_folder()
        for name in ("a", "b"):
            (root / name).mkdir()
            (root / name / "x.md").write_text("uvx a")
        (root / "a").chmod(0)
        try:
            for path, want in ((root / "a/x.md", []), (root, ["x.md"])):
                unread: list = []
                self.assertEqual(([p.name for p in iter_files(path, SKIP_DIRS, unread) if read_text(p, unread)], len(unread)), (want, 1), path)
        finally:
            (root / "a").chmod(0o700)
        with unittest.mock.patch.object(Path, "is_symlink", side_effect=PermissionError(13, "Permission denied")):
            unread = []
            self.assertEqual((list(iter_files(root, SKIP_DIRS, unread)), unread), ([], [(str(root), "Permission denied")]))

    def test_what_is_swapped_after_the_check(self):
        """A file or a folder on the way that turns into a link before it is opened."""
        for swap in ("a/b/c.md", "a/b", "a"):
            root, secret = new_folder(), new_folder()
            for place in (root, secret):
                (place / "a/b").mkdir(parents=True)
                (place / "a/b/c.md").write_text("uvx a" if place == root else "secret")
            (found,) = iter_files(root, SKIP_DIRS)
            self.assertEqual(read_text(found), "uvx a")
            (root / swap).rename(root / "old")
            (root / swap).symlink_to(secret / swap)
            unread: list = []
            self.assertIsNone(read_text(found, unread), swap)
            self.assertEqual(len(unread), 1)

    def test_skips_dependencies_locks_and_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "node_modules").mkdir()
            (root / "node_modules" / "x.md").write_text("uvx x")
            (root / "uv.lock").write_text("uvx x")
            (root / "keep.md").write_text("uvx x")
            (root / "blob.dat").write_bytes(b"\0\1\2")
            names = {p.name for p in iter_files(root, SKIP_DIRS)}
            self.assertEqual(names, {"keep.md", "blob.dat"})
            self.assertIsNone(read_text(root / "blob.dat"))
            self.assertEqual(read_text(root / "keep.md"), "uvx x")

    def test_what_cannot_be_read_is_named(self):
        root = new_folder()
        (root / "locked").mkdir()
        (root / "locked" / "a.md").write_text("uvx a")
        (root / "big.md").write_text("uvx a")
        (root / "gone.md").write_text("uvx a")
        (root / "wide.ps1").write_bytes("uvx b".encode("utf-16"))
        (root / "blob").write_bytes(b"\0\1")
        for path in ("locked", "gone.md"):
            (root / path).chmod(0)
        unread: list = []
        try:
            with unittest.mock.patch("walk.MAX_FILE_BYTES", 30):
                (root / "big.md").write_text("x" * 31)
                texts = [read_text(p, unread) for p in iter_files(root, set(), unread)]
        finally:
            for path in ("locked", "gone.md"):
                (root / path).chmod(0o700)
        self.assertEqual([t for t in texts if t], ["uvx b"])
        self.assertEqual(sorted(Path(p).name for p, _ in unread), ["big.md", "gone.md", "locked"])


if __name__ == "__main__":
    unittest.main()
