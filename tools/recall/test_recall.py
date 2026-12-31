import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import runpy
import sys
import tempfile
import types
import unittest
import urllib.error
import uuid
from unittest import mock

HERE = Path(__file__).resolve().parent
ENGINE = HERE / "recall.py"
LAUNCHER = HERE / "launcher.py"


def load_engine(home: Path, config: dict | None = None, env: dict | None = None):
    recall_home = home / ".recall"
    recall_home.mkdir(parents=True, exist_ok=True)
    if config is not None:
        (recall_home / "config.json").write_text(json.dumps(config), encoding="utf-8")
    name = f"recall_test_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(name, ENGINE)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ, {"HOME": str(home), **(env or {})}, clear=True):
        assert spec.loader is not None
        spec.loader.exec_module(module)
    return module


class RecallConfigTests(unittest.TestCase):
    def test_config_loads_role_paths_and_retrieval_mode(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            module = load_engine(home, {
                "sources": [{"label": "notes", "path": "~/notes"}],
                "db_path": "~/.recall/shared.db",
                "publish_path": "~/sync/published.db",
                "read_only": True,
                "inbox": "~/notes/_inbox",
                "retrieval_mode": "hybrid",
                "exclude_files": ["MEMORY.md"],
                "embed_url": "http://localhost:9999/v1/embeddings",
            })
            self.assertEqual(module.CFG["sources"], [("notes", str(home / "notes"))])
            self.assertEqual(module.CFG["db_path"], str(home / ".recall/shared.db"))
            self.assertEqual(module.CFG["publish_path"], str(home / "sync/published.db"))
            self.assertEqual(module.CFG["inbox"], str(home / "notes/_inbox"))
            self.assertTrue(module.CFG["read_only"])
            self.assertEqual(module.CFG["retrieval_mode"], "hybrid")
            self.assertEqual(module.CFG["exclude_files"], {"MEMORY.md"})
            self.assertEqual(module.EMBED_URL, "http://localhost:9999/v1/embeddings")

    def test_config_sources_win_while_runtime_env_overrides_role_and_mode(self):
        with tempfile.TemporaryDirectory() as td:
            module = load_engine(Path(td), {
                "sources": [{"label": "config", "path": "~/config-notes"}],
                "read_only": False,
                "retrieval_mode": "vector",
            }, {
                "RECALL_SOURCES": json.dumps({"sources": [{"label": "env", "path": "~/env-notes"}]}),
                "RECALL_READONLY": "true",
                "RECALL_RETRIEVAL_MODE": "hybrid",
            })
            self.assertEqual(module.CFG["sources"][0][0], "config")
            self.assertTrue(module.CFG["read_only"])
            self.assertEqual(module.CFG["retrieval_mode"], "hybrid")

    def test_environment_sources_are_used_when_config_has_none(self):
        with tempfile.TemporaryDirectory() as td:
            module = load_engine(Path(td), {}, {
                "RECALL_SOURCES": json.dumps({"sources": [{"label": "env", "path": "~/env-notes"}]})
            })
            self.assertEqual(module.CFG["sources"][0][0], "env")

    def test_invalid_retrieval_mode_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaisesRegex(ValueError, "retrieval_mode"):
                load_engine(Path(td), {
                    "sources": [{"label": "notes", "path": "~/notes"}],
                    "retrieval_mode": "automatic-magic",
                })

    def test_invalid_read_only_value_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaisesRegex(ValueError, "read_only"):
                load_engine(Path(td), {
                    "sources": [{"label": "notes", "path": "~/notes"}],
                    "read_only": "maybe",
                })

    def test_empty_env_override_does_not_flip_reader_to_writer(self):
        with tempfile.TemporaryDirectory() as td:
            module = load_engine(Path(td), {
                "sources": [{"label": "notes", "path": "~/notes"}],
                "read_only": True,
            }, {
                "RECALL_READONLY": "",
                "RECALL_RETRIEVAL_MODE": "",
                "RECALL_EMBED_URL": "",
            })
            self.assertTrue(module.CFG["read_only"])
            self.assertEqual(module.CFG["retrieval_mode"], "vector")
            self.assertEqual(module.EMBED_URL, "http://localhost:8080/v1/embeddings")

    def test_non_list_sources_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaisesRegex(ValueError, "sources"):
                load_engine(Path(td), {"sources": "~/notes"})

    def test_scalar_sources_entry_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaisesRegex(ValueError, "sources"):
                load_engine(Path(td), {"sources": ["~/notes"]})


class RecallCorpusTests(unittest.TestCase):
    def test_iter_files_excludes_memory_catalog_by_default(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = home / "notes"
            root.mkdir()
            (root / "fact.md").write_text("fact", encoding="utf-8")
            (root / "MEMORY.md").write_text("catalog", encoding="utf-8")
            module = load_engine(home, {"sources": [{"label": "notes", "path": str(root)}]})
            paths = [Path(path).name for _, _, path in module.iter_files()]
            self.assertEqual(paths, ["fact.md"])

    def test_syncthing_conflict_directories_are_pruned(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = home / "notes"
            conflict = root / "nested" / "topic.sync-conflict-20260101-120000-DEVICE"
            conflict.mkdir(parents=True)
            (conflict / "fact.md").write_text("conflicting fact", encoding="utf-8")
            (root / "fact.md").write_text("current fact", encoding="utf-8")
            module = load_engine(home, {"sources": [{"label": "notes", "path": str(root)}]})
            self.assertEqual([Path(path).relative_to(root).as_posix()
                              for _, _, path in module.iter_files()], ["fact.md"])

    def test_explicit_empty_exclude_files_preserves_catalog_temporarily(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = home / "notes"
            root.mkdir()
            (root / "MEMORY.md").write_text("catalog", encoding="utf-8")
            module = load_engine(home, {
                "sources": [{"label": "notes", "path": str(root)}],
                "exclude_files": [],
            })
            self.assertEqual([Path(path).name for _, _, path in module.iter_files()], ["MEMORY.md"])


    def test_syncthing_conflict_files_are_excluded_at_every_depth(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = home / "notes"
            (root / "nested").mkdir(parents=True)
            (root / "topic.sync-conflict-20260101-120000-DEVICE").mkdir()
            for rel in ("fact.md", "sync-conflict-guide.md", "nested/fact.md",
                        "fact.sync-conflict-20260101-120000-DEVICE.md",
                        "nested/fact.sync-conflict-20260102-120000-OTHER.md",
                        "topic.sync-conflict-20260101-120000-DEVICE/inside.md"):
                (root / rel).write_text("synthetic fact", encoding="utf-8")
            module = load_engine(home, {
                "sources": [{"label": "notes", "path": str(root)}],
                "exclude_files": [],
            })
            paths = {Path(path).relative_to(root).as_posix()
                     for _, _, path in module.iter_files()}
            self.assertEqual(paths, {"fact.md", "sync-conflict-guide.md", "nested/fact.md"})
            self.assertTrue((root / "fact.sync-conflict-20260101-120000-DEVICE.md").exists())


class RecallRoleTests(unittest.TestCase):
    def test_reader_refuses_index_and_publish(self):
        with tempfile.TemporaryDirectory() as td:
            module = load_engine(Path(td), {
                "sources": [{"label": "notes", "path": "~/notes"}],
                "read_only": True,
            })
            for action in (lambda: module.cmd_index(), lambda: module.cmd_publish()):
                with self.assertRaises(SystemExit) as raised:
                    action()
                self.assertEqual(raised.exception.code, 2)

    def test_frontmatter_values_are_json_quoted(self):
        with tempfile.TemporaryDirectory() as td:
            module = load_engine(Path(td), {"sources": [{"label": "notes", "path": "~/notes"}]})
            self.assertEqual(module._yaml_scalar('title: "quoted"'), '"title: \\"quoted\\""')

    def test_sql_literal_escapes_single_quotes(self):
        with tempfile.TemporaryDirectory() as td:
            module = load_engine(Path(td), {"sources": [{"label": "notes", "path": "~/notes"}]})
            self.assertEqual(module._sql_literal("a'b"), "'a''b'")

    def test_portable_citation_prefers_source_relative_path(self):
        with tempfile.TemporaryDirectory() as td:
            module = load_engine(Path(td), {"sources": [{"label": "notes", "path": "~/notes"}]})
            self.assertEqual(module._citation("notes", "/machine/a.md", "folder/a.md"), "notes/folder/a.md")


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.lastrowid = 1

    def execute(self, sql, params=()):
        self.conn.sql.append((sql.strip(), params))
        stripped = sql.strip().lower()
        if "pragma table_info(chunks)" in stripped:
            cols = ["id", "source", "path", "line", "txt", "emb"]
            if self.conn.has_rel:
                cols.insert(3, "rel")
            self._rows = [(i, name, "", 0, None, 0) for i, name in enumerate(cols)]
        else:
            self._rows = []
        return self

    def __iter__(self):
        return iter(getattr(self, "_rows", []))

    def fetchall(self):
        return getattr(self, "_rows", [])

    def fetchone(self):
        rows = getattr(self, "_rows", [])
        return rows[0] if rows else None


class FakeConn:
    def __init__(self, uri, has_rel):
        self.uri = uri
        self.has_rel = has_rel
        self.sql = []
        self.committed = 0
        self.rolled_back = 0
        self.closed = False

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.committed += 1

    def rollback(self):
        self.rolled_back += 1

    def close(self):
        self.closed = True


class FakeLibsql:
    def __init__(self, has_rel=True):
        self.has_rel = has_rel
        self.calls = []
        self.last = None

    def connect(self, target, _uri=False):
        self.calls.append((target, _uri))
        self.last = FakeConn(target, self.has_rel)
        return self.last


class RecallDbTests(unittest.TestCase):
    def _engine(self, td, config):
        return load_engine(Path(td), config)

    def test_reader_connects_read_only_uri(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._engine(td, {
                "sources": [{"label": "n", "path": "~/n"}],
                "db_path": "~/.recall/x.db", "read_only": True,
            })
            fake = FakeLibsql()
            with mock.patch.dict(sys.modules, {"libsql": fake}):
                module.connect()
            target, uri = fake.calls[0]
            self.assertTrue(target.startswith("file:") and target.endswith("?mode=ro"))
            self.assertTrue(uri)

    def test_writer_adds_rel_only_when_absent(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._engine(td, {"sources": [{"label": "n", "path": "~/n"}]})
            for has_rel in (False, True):
                fake = FakeLibsql(has_rel=has_rel)
                with mock.patch.dict(sys.modules, {"libsql": fake}):
                    module.connect()
                altered = any("add column rel" in sql.lower() for sql, _ in fake.last.sql)
                self.assertEqual(altered, not has_rel)

    def test_pre_rel_reader_selects_null_without_alter(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._engine(td, {"sources": [{"label": "n", "path": "~/n"}], "read_only": True})
            fake = FakeLibsql(has_rel=False)
            with mock.patch.dict(sys.modules, {"libsql": fake}):
                con, cur = module.connect()
                cols = module._chunk_select_columns(cur)
            self.assertIn("NULL AS rel", cols)
            self.assertFalse(any("add column" in sql.lower() for sql, _ in fake.last.sql))

    def test_post_rel_reader_selects_real_column(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._engine(td, {"sources": [{"label": "n", "path": "~/n"}], "read_only": True})
            fake = FakeLibsql(has_rel=True)
            with mock.patch.dict(sys.modules, {"libsql": fake}):
                con, cur = module.connect()
                cols = module._chunk_select_columns(cur)
            self.assertEqual(cols, "source,path,rel,line,txt")

    def test_reader_index_and_publish_exit_before_connect(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._engine(td, {
                "sources": [{"label": "n", "path": "~/n"}],
                "read_only": True, "publish_path": "~/pub.db",
            })
            boom = mock.Mock(side_effect=AssertionError("connect must not be called"))
            with mock.patch.dict(sys.modules, {"libsql": mock.Mock(connect=boom)}):
                for action in (module.cmd_index, module.cmd_publish):
                    with self.assertRaises(SystemExit) as raised:
                        action()
                    self.assertEqual(raised.exception.code, 2)

    def test_publish_escapes_quotes_and_replaces_after_vacuum(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            pub = home / "o'dir" / "pub.db"
            module = self._engine(td, {
                "sources": [{"label": "n", "path": "~/n"}],
                "publish_path": str(pub),
            })
            fake = FakeLibsql()
            order = []
            real_replace = os.replace
            def spy_replace(a, b):
                order.append(("replace", a, b))
            with mock.patch.dict(sys.modules, {"libsql": fake}), \
                 mock.patch.object(module.os, "replace", spy_replace), \
                 mock.patch.object(module.os.path, "getsize", lambda p: 0):
                module.cmd_publish()
            vacuums = [sql for sql, _ in fake.last.sql if sql.lower().startswith("vacuum into")]
            self.assertEqual(len(vacuums), 1)
            self.assertIn("'" + str(pub) + ".tmp'", vacuums[0].replace("''", "'").replace("o'dir", "o'dir"))
            self.assertIn("o''dir", vacuums[0])
            self.assertEqual(order, [("replace", str(pub) + ".tmp", str(pub))])

    def test_missing_source_root_aborts_before_deletion(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._engine(td, {"sources": [{"label": "n", "path": str(Path(td) / "gone")}]})
            boom = mock.Mock(side_effect=AssertionError("connect must not be called"))
            with mock.patch.dict(sys.modules, {"libsql": mock.Mock(connect=boom)}):
                with self.assertRaises(SystemExit) as raised:
                    module.cmd_index()
                self.assertEqual(raised.exception.code, 2)

    def test_incremental_index_backfills_rel_without_embedding(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = home / "n"
            root.mkdir()
            note = root / "folder" / "a.md"
            note.parent.mkdir()
            note.write_text("unchanged body", encoding="utf-8")
            module = self._engine(td, {"sources": [{"label": "n", "path": str(root)}]})
            con = sqlite3.connect(":memory:")
            cur = con.cursor()
            cur.execute("CREATE TABLE chunks(id INTEGER PRIMARY KEY, source, path, rel, line, txt)")
            cur.execute("CREATE TABLE files(path PRIMARY KEY, hash)")
            cur.execute("CREATE TABLE fts(txt)")
            digest = hashlib.sha1(note.read_bytes()).hexdigest()
            cur.execute("INSERT INTO chunks VALUES (1, 'n', ?, NULL, 1, 'unchanged body')",
                        (str(note),))
            cur.execute("INSERT INTO files VALUES (?, ?)", (str(note), digest))
            cur.execute("INSERT INTO fts(rowid, txt) VALUES (1, 'unchanged body')")

            with mock.patch.object(module, "embed",
                                   side_effect=AssertionError("must not re-embed")):
                changed = module._index_all_files(con, cur, commit_each=True)

            self.assertEqual(changed, 1)
            self.assertEqual(cur.execute("SELECT rel FROM chunks").fetchone()[0], "folder/a.md")
            self.assertEqual(cur.execute("SELECT COUNT(*) FROM fts").fetchone()[0], 1)
            con.close()

    def test_incremental_index_counts_and_removes_deleted_files(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = home / "n"
            root.mkdir()
            gone = root / "gone.md"
            module = self._engine(td, {"sources": [{"label": "n", "path": str(root)}]})
            con = sqlite3.connect(":memory:")
            cur = con.cursor()
            cur.execute("CREATE TABLE chunks(id INTEGER PRIMARY KEY, source, path, rel, line, txt)")
            cur.execute("CREATE TABLE files(path PRIMARY KEY, hash)")
            cur.execute("CREATE TABLE fts(txt)")
            cur.execute("INSERT INTO chunks VALUES (1, 'n', ?, 'gone.md', 1, 'stale')",
                        (str(gone),))
            cur.execute("INSERT INTO files VALUES (?, 'old-hash')", (str(gone),))
            cur.execute("INSERT INTO fts(rowid, txt) VALUES (1, 'stale')")

            changed = module._index_all_files(con, cur, commit_each=True)

            self.assertEqual(changed, 1)
            for table in ("chunks", "files", "fts"):
                self.assertEqual(cur.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
            con.close()

    def test_walk_error_aborts_before_stale_file_pruning(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = home / "n"
            root.mkdir()
            indexed = root / "keep.md"
            module = self._engine(td, {"sources": [{"label": "n", "path": str(root)}]})
            con = sqlite3.connect(":memory:")
            cur = con.cursor()
            cur.execute("CREATE TABLE chunks(id INTEGER PRIMARY KEY, source, path, rel, line, txt)")
            cur.execute("CREATE TABLE files(path PRIMARY KEY, hash)")
            cur.execute("INSERT INTO chunks VALUES (1, 'n', ?, 'keep.md', 1, 'keep')",
                        (str(indexed),))
            cur.execute("INSERT INTO files VALUES (?, 'old-hash')", (str(indexed),))

            def failed_walk(root_path, onerror):
                onerror(PermissionError(f"cannot read {root_path}"))

            with mock.patch.object(module.os, "walk", side_effect=failed_walk):
                with self.assertRaises(PermissionError):
                    module._index_all_files(con, cur, commit_each=True)

            self.assertEqual(cur.execute("SELECT COUNT(*) FROM chunks").fetchone()[0], 1)
            self.assertEqual(cur.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)
            con.close()

    def test_rebuild_rolls_back_on_embed_failure(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = home / "n"
            root.mkdir()
            (root / "a.md").write_text("body text here", encoding="utf-8")
            module = self._engine(td, {"sources": [{"label": "n", "path": str(root)}]})
            fake = FakeLibsql()
            with mock.patch.dict(sys.modules, {"libsql": fake}), \
                 mock.patch.object(module, "embed", side_effect=OSError("embedder down")):
                with self.assertRaises(OSError):
                    module.cmd_index(rebuild=True)
            self.assertGreaterEqual(fake.last.rolled_back, 1)
            # the only commit is connect()'s schema setup; the rebuild data
            # transaction is rolled back, never committed
            self.assertEqual(fake.last.committed, 1)


def _http_error(code, body):
    return urllib.error.HTTPError("http://embed", code, "error", {}, io.BytesIO(body))


TOO_LONG_BODY = (b'{"error":{"code":500,"message":"input (4893 tokens) is too large '
                 b'to process. increase the physical batch size (current batch size: 2048)"}}')


class RecallOversizeChunkTests(unittest.TestCase):
    """A chunk over the embedder's token limit is split, not fatal."""

    def _index_db(self):
        con = sqlite3.connect(":memory:")
        con.create_function("vector32", 1, lambda text: text)
        cur = con.cursor()
        cur.execute("CREATE TABLE chunks(id INTEGER PRIMARY KEY, source, path, rel, line, txt, emb)")
        cur.execute("CREATE TABLE files(path PRIMARY KEY, hash)")
        cur.execute("CREATE TABLE fts(txt)")
        return con, cur

    def _engine_with_root(self, td):
        root = Path(td) / "n"
        root.mkdir()
        module = load_engine(Path(td), {"sources": [{"label": "n", "path": str(root)}]})
        return module, root

    @staticmethod
    def _embed_up_to(module, limit):
        """A fake embedder that refuses any text longer than `limit` chars."""
        def fake(text, is_query):
            if len(text) > limit:
                raise module.EmbedTooLong(f"{len(text)} chars")
            return [0.0] * 768
        return fake

    def test_embed_does_not_retry_a_too_long_rejection_sent_as_500(self):
        with tempfile.TemporaryDirectory() as td:
            module = load_engine(Path(td), {"sources": [{"label": "n", "path": "~/n"}]})
            urlopen = mock.Mock(side_effect=_http_error(500, TOO_LONG_BODY))
            with mock.patch.object(module.urllib.request, "urlopen", urlopen):
                with self.assertRaises(module.EmbedTooLong):
                    module.embed("x", is_query=False)
            self.assertEqual(urlopen.call_count, 1)

    def test_embed_still_retries_an_ordinary_500(self):
        with tempfile.TemporaryDirectory() as td:
            module = load_engine(Path(td), {"sources": [{"label": "n", "path": "~/n"}]})
            urlopen = mock.Mock(side_effect=lambda *a, **k: (_ for _ in ()).throw(
                _http_error(500, b"model is loading")))
            with mock.patch.object(module.urllib.request, "urlopen", urlopen), \
                 mock.patch("time.sleep"):
                with self.assertRaises(module.EmbedUnavailable) as caught:
                    module.embed("x", is_query=False, _tries=3)
            self.assertNotIsInstance(caught.exception, module.EmbedTooLong)
            self.assertEqual(urlopen.call_count, 3)

    def test_split_prefers_line_end_then_space_then_middle(self):
        with tempfile.TemporaryDirectory() as td:
            module = load_engine(Path(td), {"sources": [{"label": "n", "path": "~/n"}]})
            self.assertEqual(module._split_near_middle("aaaa bbb\ncccc dddd"),
                             ("aaaa bbb", "cccc dddd"))
            self.assertEqual(module._split_near_middle("aaaa bbbb cccc"),
                             ("aaaa bbbb", "cccc"))
            self.assertEqual(module._split_near_middle("abcdefgh"), ("abcd", "efgh"))
            # a line end right at the edge is ignored so neither part is tiny
            self.assertEqual(module._split_near_middle("a\nbbbbbbbb cccccccc"),
                             ("a\nbbbbbbbb", "cccccccc"))

    def test_one_long_line_is_indexed_whole_in_pieces(self):
        with tempfile.TemporaryDirectory() as td:
            module, root = self._engine_with_root(td)
            words = " ".join(f"word{i:04d}" for i in range(600))   # one 5,399-char line
            (root / "long.md").write_text("intro\n" + words, encoding="utf-8")
            con, cur = self._index_db()
            with mock.patch.object(module, "embed", self._embed_up_to(module, 1000)):
                changed = module._index_all_files(con, cur, commit_each=True)

            self.assertEqual(changed, 1)
            rows = cur.execute("SELECT line, txt FROM chunks ORDER BY id").fetchall()
            self.assertGreater(len(rows), 1)
            self.assertTrue(all(len(txt) <= 1000 for _, txt in rows))
            self.assertEqual({line for line, _ in rows}, {1})
            self.assertEqual(" ".join(txt for _, txt in rows).split(),
                             ["intro"] + words.split())
            self.assertEqual(cur.execute("SELECT COUNT(*) FROM fts").fetchone()[0], len(rows))
            self.assertEqual(cur.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)
            con.close()

    def test_file_refused_even_when_split_is_skipped_and_keeps_old_rows(self):
        with tempfile.TemporaryDirectory() as td:
            module, root = self._engine_with_root(td)
            bad, good = root / "bad.md", root / "good.md"
            bad.write_text("fine first part\n" + "x" * 5000, encoding="utf-8")
            good.write_text("good body", encoding="utf-8")
            con, cur = self._index_db()
            cur.execute("INSERT INTO chunks VALUES (1, 'n', ?, 'bad.md', 1, 'old text', '[]')",
                        (str(bad),))
            cur.execute("INSERT INTO fts(rowid, txt) VALUES (1, 'old text')")
            cur.execute("INSERT INTO files VALUES (?, 'old-hash')", (str(bad),))
            con.commit()

            stderr = io.StringIO()
            with mock.patch.object(module, "embed", self._embed_up_to(module, 50)), \
                 contextlib.redirect_stderr(stderr):
                changed = module._index_all_files(con, cur, commit_each=True)

            self.assertEqual(changed, 1)                      # only good.md
            self.assertEqual(
                cur.execute("SELECT txt FROM chunks WHERE path=?", (str(bad),)).fetchall(),
                [("old text",)])
            self.assertEqual(
                cur.execute("SELECT hash FROM files WHERE path=?", (str(bad),)).fetchone()[0],
                "old-hash")
            self.assertEqual(
                cur.execute("SELECT txt FROM chunks WHERE path=?", (str(good),)).fetchall(),
                [("good body",)])
            self.assertEqual(cur.execute("SELECT COUNT(*) FROM fts").fetchone()[0], 2)
            self.assertIn("SKIPPED", stderr.getvalue())
            self.assertIn("1 files skipped", stderr.getvalue())
            con.close()

    def test_embedder_down_still_aborts_the_run(self):
        with tempfile.TemporaryDirectory() as td:
            module, root = self._engine_with_root(td)
            (root / "a.md").write_text("body", encoding="utf-8")
            con, cur = self._index_db()
            down = mock.Mock(side_effect=module.EmbedUnavailable("connection refused"))
            with mock.patch.object(module, "embed", down):
                with self.assertRaises(module.EmbedUnavailable):
                    module._index_all_files(con, cur, commit_each=True)
            self.assertEqual(down.call_count, 1)
            con.close()


class _Reply:
    """A 200 response body for a patched urlopen."""

    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.body


class RecallEmbedAttemptTests(unittest.TestCase):
    """A search fails fast when the embedder is down; indexing rides it out."""

    def _module(self, td, mode="vector"):
        return load_engine(Path(td), {"sources": [{"label": "n", "path": "~/n"}],
                                      "retrieval_mode": mode})

    def test_query_makes_one_attempt_with_the_short_timeout(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td)
            urlopen = mock.Mock(side_effect=urllib.error.URLError("connection refused"))
            sleep = mock.Mock()
            with mock.patch.object(module.urllib.request, "urlopen", urlopen), \
                 mock.patch("time.sleep", sleep):
                with self.assertRaises(module.EmbedUnavailable):
                    module.embed("x", is_query=True)
            self.assertEqual(urlopen.call_count, 1)
            self.assertEqual(urlopen.call_args.kwargs["timeout"], module.QUERY_EMBED_TIMEOUT)
            self.assertEqual(module.QUERY_EMBED_TIMEOUT, 5)
            sleep.assert_not_called()

    def test_indexing_still_retries_with_the_long_timeout(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td)
            urlopen = mock.Mock(side_effect=urllib.error.URLError("connection refused"))
            with mock.patch.object(module.urllib.request, "urlopen", urlopen), \
                 mock.patch("time.sleep"):
                with self.assertRaises(module.EmbedUnavailable):
                    module.embed("x", is_query=False)
            self.assertEqual(urlopen.call_count, 5)
            self.assertEqual({c.kwargs["timeout"] for c in urlopen.call_args_list}, {120})

    def test_a_query_timeout_is_one_attempt_too(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td)
            urlopen = mock.Mock(side_effect=TimeoutError("timed out"))
            with mock.patch.object(module.urllib.request, "urlopen", urlopen), \
                 mock.patch("time.sleep"):
                with self.assertRaises(module.EmbedUnavailable):
                    module.embed("x", is_query=True)
            self.assertEqual(urlopen.call_count, 1)

    def test_a_good_reply_returns_the_vector(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td)
            reply = _Reply(b'{"data": [{"embedding": [0.5, 0.25]}]}')
            with mock.patch.object(module.urllib.request, "urlopen", return_value=reply):
                self.assertEqual(module.embed("x", is_query=True), [0.5, 0.25])

    def test_malformed_200_raises_embed_unavailable_without_retry(self):
        bodies = [b"<html>not json</html>", b'{"data": []}', b'{"error": "nope"}',
                  b"[1, 2]", b'{"data": [{"vector": []}]}', b"\xff\xfe"]
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td)
            for body in bodies:
                for is_query in (True, False):
                    with self.subTest(body=body, is_query=is_query):
                        urlopen = mock.Mock(return_value=_Reply(body))
                        with mock.patch.object(module.urllib.request, "urlopen", urlopen), \
                             mock.patch("time.sleep"):
                            with self.assertRaises(module.EmbedUnavailable) as caught:
                                module.embed("x", is_query=is_query)
                        self.assertNotIsInstance(caught.exception, module.EmbedTooLong)
                        self.assertIn("unexpected reply", str(caught.exception))
                        self.assertEqual(urlopen.call_count, 1)

    def test_search_with_malformed_reply_falls_back_to_keyword_results(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td)
            rows = {i: ("n", "/m/n/a.md", "a.md", 3, f"chunk {i} body") for i in (3, 4)}
            cur = _RecallCursor(True, vec_ids=[1, 2], fts_ids=[3, 4], rows=rows)
            con = types.SimpleNamespace(cursor=lambda: cur)
            with mock.patch.object(module, "connect", return_value=(con, cur)), \
                 mock.patch.object(module.urllib.request, "urlopen",
                                   return_value=_Reply(b'{"data": []}')), \
                 contextlib.redirect_stdout(io.StringIO()) as out, \
                 contextlib.redirect_stderr(io.StringIO()) as err:
                module.cmd_recall("some query", k=3)
            self.assertIn("[K] n/a.md:3", out.getvalue())
            self.assertNotIn("[V", out.getvalue())
            self.assertIn("falling back to keyword-only", err.getvalue())


class _RecallCursor:
    """Minimal cursor for exercising cmd_recall ranking paths. Vector scan
    returns vec_ids in order; FTS MATCH returns fts_ids; row lookups return a
    synthetic chunk. `rank_raises` forces a damaged-rank FTS error once.
    `best_distance` is the cosine distance of the first vector row (0.0 = an
    exact match, so no low-confidence note by default)."""

    def __init__(self, has_rel, vec_ids, fts_ids, rows, rank_raises=False,
                 best_distance=0.0):
        self.has_rel = has_rel
        self.vec_ids = vec_ids
        self.fts_ids = fts_ids
        self.rows = rows
        self.rank_raises = rank_raises
        self.best_distance = best_distance
        self._result = []

    def execute(self, sql, params=()):
        s = " ".join(sql.lower().split())
        if "pragma table_info(chunks)" in s:
            cols = ["id", "source", "path", "line", "txt", "emb"]
            if self.has_rel:
                cols.insert(3, "rel")
            self._result = [(i, n, "", 0, None, 0) for i, n in enumerate(cols)]
        elif "vector_distance_cos" in s:
            # (id, distance) rows, closest first
            self._result = [(i, self.best_distance + n * 0.01)
                            for n, i in enumerate(self.vec_ids)]
        elif "from fts where fts match" in s and "order by rank" in s:
            if self.rank_raises:
                self.rank_raises = False
                raise __import__("sqlite3").DatabaseError("database disk image is malformed")
            self._result = [(i,) for i in self.fts_ids]
        elif "from fts where fts match" in s:
            self._result = [(i,) for i in self.fts_ids]
        elif "from chunks where id=?" in s:
            self._result = [self.rows[params[0]]]
        elif "count(*)" in s:
            self._result = [(0, 0)]
        else:
            self._result = []
        return self

    def fetchall(self):
        return self._result


def _run_recall(module, cur, mode=None, embed_ok=True):
    con = types.SimpleNamespace(cursor=lambda: cur)
    embed = (mock.Mock(return_value=[0.0] * 768) if embed_ok
             else mock.Mock(side_effect=module.EmbedUnavailable("embedder down")))
    buf = []
    with mock.patch.object(module, "connect", return_value=(con, cur)), \
         mock.patch.object(module, "embed", embed), \
         mock.patch("builtins.print", lambda *a, **k: buf.append(" ".join(str(x) for x in a))
                    if k.get("file") is None else None):
        module.cmd_recall("some query text", k=3, mode=mode)
    return "\n".join(buf)


class RecallRankingTests(unittest.TestCase):
    def _module(self, td, mode):
        return load_engine(Path(td), {
            "sources": [{"label": "notes", "path": "~/notes"}],
            "retrieval_mode": mode,
        })

    def _rows(self, ids, rel="folder/a.md"):
        return {i: ("notes", "/machine/notes/folder/a.md", rel, 10, f"chunk {i} body")
                for i in ids}

    def test_configured_vector_mode_keeps_vector_order(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td, "vector")
            cur = _RecallCursor(True, vec_ids=[5, 6, 7], fts_ids=[9, 6],
                                rows=self._rows([5, 6, 7, 9]))
            out = _run_recall(module, cur)
            first_lines = [ln for ln in out.splitlines() if ln.startswith("[")]
            # vector order 5,6,7 preserved; 9 (fts-only) excluded
            self.assertEqual(len(first_lines), 3)
            self.assertTrue(first_lines[0].startswith("[V+K]") or first_lines[0].startswith("[V]"))

    def test_configured_hybrid_mode_uses_rrf(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td, "hybrid")
            # 9 is fts-only but high FTS rank; hybrid must surface it
            cur = _RecallCursor(True, vec_ids=[5, 6], fts_ids=[9, 5],
                                rows=self._rows([5, 6, 9]))
            out = _run_recall(module, cur)
            self.assertIn("notes/folder/a.md:10", out)
            self.assertIn("[K]", out)

    def test_query_flag_overrides_configured_mode(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td, "vector")
            cur = _RecallCursor(True, vec_ids=[1], fts_ids=[2, 1],
                                rows=self._rows([1, 2]))
            out = _run_recall(module, cur, mode="hybrid")
            self.assertIn("[K]", out)  # fts-only doc 2 present under forced hybrid

    def test_embedder_down_degrades_to_keyword_only(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td, "vector")
            cur = _RecallCursor(True, vec_ids=[], fts_ids=[3, 4],
                                rows=self._rows([3, 4]))
            out = _run_recall(module, cur, embed_ok=False)
            self.assertIn("[K]", out)
            self.assertNotIn("[V", out)

    def test_damaged_fts_rank_retries_unranked(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td, "hybrid")
            cur = _RecallCursor(True, vec_ids=[1], fts_ids=[2],
                                rows=self._rows([1, 2]), rank_raises=True)
            out = _run_recall(module, cur)
            self.assertIn("folder/a.md:10", out)

    def test_leftover_keyword_entry_is_skipped(self):
        """A keyword entry whose chunk is gone must not reach the results: the
        display step has no row to print and the whole search would crash."""
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td, "hybrid")
            cur = sqlite3.connect(":memory:").cursor()
            cur.execute("CREATE TABLE chunks(id INTEGER PRIMARY KEY, txt TEXT)")
            cur.execute("CREATE VIRTUAL TABLE fts USING fts5(txt, content='chunks', content_rowid='id')")
            cur.execute("INSERT INTO chunks VALUES (2, 'parking garage notes')")
            for rowid, txt in ((1, "parking"), (2, "parking garage notes")):
                cur.execute("INSERT INTO fts(rowid, txt) VALUES (?, ?)", (rowid, txt))
            # pool=1: the leftover must not use up the only slot either
            self.assertEqual(module._fts_ids(cur, "parking", 1), [2])

    def test_both_arms_unavailable_prints_no_matches(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td, "vector")
            cur = _RecallCursor(True, vec_ids=[], fts_ids=[], rows={})
            out = _run_recall(module, cur, embed_ok=False)
            self.assertIn("(no matches)", out)

    def test_null_rel_uses_fallback_citation(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td, "vector")
            rows = {1: ("notes", os.path.join(str(Path(td)), "notes", "a.md"), None, 4, "body")}
            cur = _RecallCursor(False, vec_ids=[1], fts_ids=[], rows=rows)
            out = _run_recall(module, cur)
            self.assertIn("notes/a.md:4", out)

    def test_reader_query_without_snapshot_gives_clear_error(self):
        with tempfile.TemporaryDirectory() as td:
            module = load_engine(Path(td), {
                "sources": [{"label": "n", "path": "~/n"}],
                "db_path": "~/.recall/missing.db", "read_only": True,
            })
            boom = mock.Mock(side_effect=AssertionError("connect must not be called"))
            with mock.patch.dict(sys.modules, {"libsql": mock.Mock(connect=boom)}):
                with self.assertRaises(SystemExit) as raised:
                    module.cmd_recall("anything")
            self.assertEqual(raised.exception.code, 2)


class RecallQueryLogTests(unittest.TestCase):
    def _module(self, td, config=None, env=None):
        return load_engine(Path(td), {
            "sources": [{"label": "notes", "path": "~/notes"}],
            "retrieval_mode": "hybrid", **(config or {}),
        }, env)

    def _rows(self, ids):
        return {i: ("notes", "/machine/notes/folder/a.md", "folder/a.md", 10, f"chunk {i} body")
                for i in ids}

    def _search(self, module, **kwargs):
        cur = _RecallCursor(True, vec_ids=[5, 6], fts_ids=[9, 5], rows=self._rows([5, 6, 9]))
        con = types.SimpleNamespace(cursor=lambda: cur)
        with mock.patch.object(module, "connect", return_value=(con, cur)), \
             mock.patch.object(module, "embed", mock.Mock(return_value=[0.0] * 768)), \
             contextlib.redirect_stdout(io.StringIO()) as out, \
             contextlib.redirect_stderr(io.StringIO()) as err:
            module.cmd_recall("where is the lease", k=3, **kwargs)
        return out.getvalue(), err.getvalue()

    def _lines(self, td):
        path = Path(td) / ".recall" / "logs" / "queries.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def test_search_appends_query_caller_and_ranked_hits(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td)
            self._search(module, caller="pi")
            self._search(module, caller="pi")
            first, second = self._lines(td)
            self.assertEqual(first["caller"], "pi")
            self.assertEqual(first["query"], "where is the lease")
            self.assertEqual((first["k"], first["mode"]), (3, "hybrid"))
            self.assertEqual(first["hits"][0],
                             {"cite": "notes/folder/a.md:10", "tag": "V+K",
                              "vec_rank": 1, "fts_rank": 2})
            self.assertEqual(len(first["hits"]), 3)
            self.assertIsInstance(first["ms"], int)
            self.assertEqual(second["query"], first["query"])

    def test_log_file_is_private_to_the_owner(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td)
            self._search(module)
            mode = (Path(td) / ".recall" / "logs" / "queries.jsonl").stat().st_mode & 0o777
            self.assertEqual(mode, 0o600)

    def test_caller_comes_from_env_then_defaults_to_unknown(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td)
            with mock.patch.dict(os.environ, {"RECALL_CALLER": "lenny-attach"}):
                self._search(module)
                self._search(module, caller="flag-wins")
            with mock.patch.dict(os.environ, {}, clear=True):
                self._search(module)
            self.assertEqual([r["caller"] for r in self._lines(td)],
                             ["lenny-attach", "flag-wins", "unknown"])

    def test_no_match_search_is_still_logged(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td)
            cur = _RecallCursor(True, vec_ids=[], fts_ids=[], rows={})
            _run_recall(module, cur, embed_ok=False)
            (record,) = self._lines(td)
            self.assertEqual(record["hits"], [])

    def test_query_log_false_writes_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td, {"query_log": False})
            self._search(module)
            self.assertFalse((Path(td) / ".recall" / "logs" / "queries.jsonl").exists())

    def test_env_can_switch_the_log_off_or_move_it(self):
        with tempfile.TemporaryDirectory() as td:
            off = self._module(td, env={"RECALL_QUERY_LOG": "off"})
            self.assertIsNone(off.QUERY_LOG)
            moved = self._module(td, env={"RECALL_QUERY_LOG": str(Path(td) / "q.jsonl")})
            self._search(moved)
            self.assertTrue((Path(td) / "q.jsonl").exists())

    def test_unwritable_log_never_breaks_the_search(self):
        with tempfile.TemporaryDirectory() as td:
            blocker = Path(td) / "not-a-dir"
            blocker.write_text("x", encoding="utf-8")
            module = self._module(td, {"query_log": str(blocker / "queries.jsonl")})
            out, err = self._search(module)
            self.assertIn("notes/folder/a.md:10", out)
            self.assertIn("query log unavailable", err)

    def test_full_log_rotates_to_one_backup(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td)
            module.QUERY_LOG_MAX_BYTES = 1
            self._search(module, caller="first")
            self._search(module, caller="second")
            backup = Path(td) / ".recall" / "logs" / "queries.jsonl.1"
            self.assertEqual(json.loads(backup.read_text(encoding="utf-8"))["caller"], "first")
            self.assertEqual([r["caller"] for r in self._lines(td)], ["second"])


class RecallSnippetTests(unittest.TestCase):
    """The printed snippet shows the part of the chunk that matched the query."""

    @staticmethod
    def _head(txt):
        # what cmd_recall printed before snippets followed the match
        import textwrap
        return textwrap.shorten(txt.replace("\n", " "), width=280, placeholder=" …")

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.module = load_engine(Path(self._td.name), {"sources": [{"label": "n", "path": "~/n"}]})
        filler = " ".join(f"filler{i:03d}" for i in range(120))      # ~1,100 chars
        self.long = filler + "\nthe lease renewal is due in March.\n" + "end words " * 5

    def tearDown(self):
        self._td.cleanup()

    def test_match_near_the_end_of_a_long_chunk_is_shown(self):
        snippet = self.module._snippet(self.long, "when is the lease due")
        self.assertIn("lease renewal is due in March.", snippet)
        self.assertTrue(snippet.startswith("… "))
        self.assertNotIn("lease", self._head(self.long))
        self.assertLessEqual(len(snippet), 280)

    def test_no_match_gives_the_head_exactly(self):
        self.assertEqual(self.module._snippet(self.long, "zebra giraffe"), self._head(self.long))
        self.assertEqual(self.module._snippet(self.long, ""), self._head(self.long))

    def test_match_in_the_head_gives_the_head_exactly(self):
        # filler005 is in the head; the later "lease" must not move the window
        self.assertEqual(self.module._snippet(self.long, "lease filler005"), self._head(self.long))

    def test_short_chunk_is_printed_whole_as_before(self):
        txt = "a short\nnote about the lease"
        self.assertEqual(self.module._snippet(txt, "lease"), self._head(txt))

    def test_width_is_respected_for_every_anchor_position(self):
        words = [f"w{i:04d}" for i in range(400)]
        txt = " ".join(words)
        for target in words[::7]:
            for width in (280, 120):
                snippet = self.module._snippet(txt, target, width=width)
                with self.subTest(target=target, width=width):
                    self.assertLessEqual(len(snippet), width)
                    self.assertIn(target, snippet.split())

    def test_window_starts_on_a_word_boundary_and_marks_both_cuts(self):
        txt = " ".join(f"alpha{i:03d}" for i in range(80)) + " needle " + \
              " ".join(f"omega{i:03d}" for i in range(80))
        snippet = self.module._snippet(txt, "needle")
        self.assertTrue(snippet.startswith("… alpha"))
        self.assertTrue(snippet.endswith(" …"))
        self.assertIn(snippet[2:-2], txt)            # whole words, in order

    def test_common_words_are_not_used_as_the_anchor(self):
        # "the" occurs in the head; the anchor should be "lease" further on
        txt = "the " + self.long
        self.assertIn("lease renewal", self.module._snippet(txt, "the lease"))

    def test_falls_back_to_a_common_word_when_nothing_else_occurs(self):
        snippet = self.module._snippet(self.long, "the zebra")
        self.assertIn("the lease", snippet)

    def test_anchor_is_a_whole_word_and_case_insensitive(self):
        txt = " ".join(f"filler{i:03d}" for i in range(60)) + " release notes " + \
              " ".join(f"pad{i:03d}" for i in range(60)) + " The LEASE ends."
        snippet = self.module._snippet(txt, "lease")
        self.assertIn("The LEASE ends.", snippet)
        self.assertNotIn("release", snippet)

    def test_cmd_recall_prints_the_centred_snippet_and_keeps_the_hit_line(self):
        rows = {1: ("n", "/m/n/a.md", "a.md", 7, self.long)}
        cur = _RecallCursor(True, vec_ids=[1], fts_ids=[1], rows=rows)
        con = types.SimpleNamespace(cursor=lambda: cur)
        with mock.patch.object(self.module, "connect", return_value=(con, cur)), \
             mock.patch.object(self.module, "embed", mock.Mock(return_value=[0.0] * 768)), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.module.cmd_recall("when is the lease due", k=1)
        lines = out.getvalue().splitlines()
        self.assertEqual(lines[0], "[V+K] n/a.md:7")
        self.assertTrue(lines[1].startswith("    … "))
        self.assertIn("lease renewal", lines[1])


class RecallMinResultsTests(unittest.TestCase):
    """min_results adds short rows for notes not already shown; the caller's own rows
    never change."""

    def _search(self, k, min_results, roots=None, **kwargs):
        long = "lease " + " ".join(f"filler{i:03}" for i in range(80))
        # chunk ids in rank order; 1 and 2 are the same note, as are 3 and 4
        rels = {1: "a.md", 2: "a.md", 3: "b.md", 4: "b.md", 5: "c.md", 6: "d.md"}
        roots = roots or {}
        rows = {i: ("n", f"{roots.get(i, '/m/n')}/{rel}", rel, i, long) for i, rel in rels.items()}
        cur = _RecallCursor(True, vec_ids=list(rels), fts_ids=[], rows=rows)
        con = types.SimpleNamespace(cursor=lambda: cur)
        with tempfile.TemporaryDirectory() as td:
            module = load_engine(Path(td), {
                "sources": [{"label": "n", "path": "~/n"}],
                "retrieval_mode": "vector", "min_results": min_results})
            log = mock.Mock()
            with mock.patch.object(module, "connect", return_value=(con, cur)), \
                 mock.patch.object(module, "embed", mock.Mock(return_value=[0.0] * 768)), \
                 mock.patch.object(module, "_log_query", log), \
                 contextlib.redirect_stdout(io.StringIO()) as out:
                module.cmd_recall("lease", k=k, **kwargs)
        return out.getvalue(), log.call_args.args[0]

    def _cites(self, out):
        return [line.split("] ")[1] for line in out.splitlines() if line.startswith("[")]

    def test_off_by_default_and_when_the_caller_asks_for_enough(self):
        self.assertEqual(self._cites(self._search(2, 0)[0]), ["n/a.md:1", "n/a.md:2"])
        self.assertEqual(self._search(4, 0)[0], self._search(4, 4)[0])

    def test_adds_one_row_per_new_note_after_the_callers_rows(self):
        out, _ = self._search(1, 3)
        self.assertEqual(self._cites(out), ["n/a.md:1", "n/b.md:3", "n/c.md:5"])

    def test_two_files_with_the_same_citation_are_both_listed(self):
        """Two source folders may share a label, so the citation is not the file."""
        out, _ = self._search(1, 2, roots={2: "/m/other"})
        self.assertEqual(self._cites(out), ["n/a.md:1", "n/a.md:2"])

    def test_the_callers_rows_are_byte_identical(self):
        self.assertTrue(self._search(2, 10)[0].startswith(self._search(2, 0)[0]))

    def test_stops_when_the_pool_runs_out(self):
        self.assertEqual(len(self._cites(self._search(1, 50)[0])), 4)

    def test_added_rows_are_short_and_marked_in_the_log(self):
        out, record = self._search(1, 3)
        snippets = [line.strip() for line in out.splitlines() if line.startswith("    ")]
        self.assertGreater(len(snippets[0]), 200)
        self.assertTrue(all(len(s) <= 120 for s in snippets[1:]))
        self.assertEqual([h.get("extra", False) for h in record["hits"]], [False, True, True])
        self.assertEqual(record["k"], 1)

    def test_k_zero_still_prints_no_matches(self):
        self.assertEqual(self._search(0, 10)[0], "(no matches)\n")

    def test_bad_values_are_refused_and_env_overrides(self):
        base = {"sources": [{"label": "n", "path": "~/n"}]}
        for bad in (-1, True, "many", 2.5, None):
            with self.subTest(bad=bad), tempfile.TemporaryDirectory() as td:
                with self.assertRaisesRegex(ValueError, "min_results"):
                    load_engine(Path(td), {**base, "min_results": bad})
        with tempfile.TemporaryDirectory() as td:
            module = load_engine(Path(td), {**base, "min_results": 10},
                                 {"RECALL_MIN_RESULTS": "0"})
            self.assertEqual(module.MIN_RESULTS, 0)


class RecallLowConfidenceTests(unittest.TestCase):
    """A weak best match gets one note line before the hits; hit lines are unchanged."""

    NOTE = "the answer may not be in the index."

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.module = load_engine(Path(self._td.name), {
            "sources": [{"label": "notes", "path": "~/notes"}], "retrieval_mode": "hybrid"})
        self.rows = {i: ("notes", "/machine/notes/a.md", "a.md", 10, f"chunk {i} body")
                     for i in (5, 6, 9)}

    def tearDown(self):
        self._td.cleanup()

    def _search(self, best_distance, embed_ok=True):
        cur = _RecallCursor(True, vec_ids=[5, 6], fts_ids=[9, 5], rows=self.rows,
                            best_distance=best_distance)
        con = types.SimpleNamespace(cursor=lambda: cur)
        embed = (mock.Mock(return_value=[0.0] * 768) if embed_ok
                 else mock.Mock(side_effect=self.module.EmbedUnavailable("down")))
        log = mock.Mock()
        with mock.patch.object(self.module, "connect", return_value=(con, cur)), \
             mock.patch.object(self.module, "embed", embed), \
             mock.patch.object(self.module, "_log_query", log), \
             contextlib.redirect_stdout(io.StringIO()) as out, \
             contextlib.redirect_stderr(io.StringIO()):
            self.module.cmd_recall("where is the lease", k=3)
        return out.getvalue(), log.call_args.args[0]

    def test_low_best_match_prints_the_note_first(self):
        sim = self.module.LOW_CONFIDENCE_SIM - 0.05
        out, _ = self._search(best_distance=1 - sim)
        first = out.splitlines()[0]
        self.assertEqual(first, f"note: low confidence (best match {sim:.2f}); {self.NOTE}")

    def test_high_best_match_prints_no_note(self):
        out, _ = self._search(best_distance=1 - (self.module.LOW_CONFIDENCE_SIM + 0.05))
        self.assertNotIn("low confidence", out)
        self.assertTrue(out.startswith("[V+K] notes/a.md:10\n"))

    def test_keyword_fallback_prints_no_note(self):
        out, record = self._search(best_distance=0.99, embed_ok=False)
        self.assertNotIn("low confidence", out)
        self.assertIn("[K] notes/a.md:10", out)
        self.assertIsNone(record["best_sim"])

    def test_log_record_has_the_rounded_best_similarity(self):
        _, record = self._search(best_distance=0.123456789)
        self.assertEqual(record["best_sim"], round(1 - 0.123456789, 4))

    def test_hit_lines_are_identical_with_and_without_the_note(self):
        low, _ = self._search(best_distance=0.99)
        high, _ = self._search(best_distance=0.01)
        self.assertEqual(low.splitlines()[1:], high.splitlines())
        self.assertEqual(len(low.splitlines()), len(high.splitlines()) + 1)


class RecallAddTests(unittest.TestCase):
    def setUp(self):
        # cmd_add prints the created path to stdout by design; keep it out of the
        # test runner output.
        # enterContext needs Python 3.11; this is the same thing spelled for 3.10.
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def _module(self, td, **extra):
        root = Path(td) / "notes"
        root.mkdir(exist_ok=True)
        cfg = {"sources": [{"label": "notes", "path": str(root)}],
               "inbox": str(root / "_inbox")}
        cfg.update(extra)
        return load_engine(Path(td), cfg)

    def test_empty_text_exits_two(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td)
            with self.assertRaises(SystemExit) as raised:
                module.cmd_add("   ")
            self.assertEqual(raised.exception.code, 2)

    def test_reader_writes_note_and_never_indexes(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td, read_only=True)
            with mock.patch.object(module, "cmd_index",
                                   side_effect=AssertionError("reader must not index")):
                path = module.cmd_add("a durable fact", source="cli")
            self.assertTrue(os.path.exists(path))
            self.assertEqual(len(list((Path(td) / "notes" / "_inbox").iterdir())), 1)

    def test_add_rejects_inbox_the_indexer_cannot_walk(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            invalid = [home / "outside", home / "notes" / "_archive" / "inbox"]
            symlink_target = home / "symlink-target"
            symlink_target.mkdir()
            (home / "notes").mkdir()
            (home / "notes" / "linked").symlink_to(symlink_target, target_is_directory=True)
            invalid.append(home / "notes" / "linked" / "inbox")
            for inbox in invalid:
                with self.subTest(inbox=inbox):
                    module = self._module(td, inbox=str(inbox))
                    with mock.patch.object(
                            module, "cmd_index",
                            side_effect=AssertionError("invalid inbox must not index")):
                        with self.assertRaises(SystemExit) as raised:
                            module.cmd_add("a durable fact")
                    self.assertEqual(raised.exception.code, 2)
                    self.assertFalse(inbox.exists())

            missing_root = home / "missing-source"
            module = load_engine(home, {
                "sources": [{"label": "missing", "path": str(missing_root)}],
                "inbox": str(missing_root / "_inbox"),
            })
            with self.assertRaises(SystemExit) as raised:
                module.cmd_add("must not recreate an unmounted source")
            self.assertEqual(raised.exception.code, 2)
            self.assertFalse(missing_root.exists())

    def test_writer_indexes_then_publishes_only_with_flag(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td, publish_path=str(Path(td) / "pub.db"))
            with mock.patch.object(module, "cmd_index") as idx, \
                 mock.patch.object(module, "cmd_publish") as pub:
                module.cmd_add("fact one")
                idx.assert_called_once()
                pub.assert_not_called()
                module.cmd_add("fact two", publish=True)
                pub.assert_called_once()

    def test_quoted_source_and_title_produce_valid_frontmatter(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td)
            with mock.patch.object(module, "cmd_index"):
                path = module.cmd_add("body", source='we: "x"', title='t: "y"')
            text = Path(path).read_text(encoding="utf-8")
            self.assertIn('source: "we: \\"x\\""', text)
            self.assertIn('title: "t: \\"y\\""', text)

    def test_note_saved_even_when_indexing_embed_fails(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td)
            with mock.patch.object(module, "cmd_index",
                                   side_effect=module.EmbedUnavailable("embedder down")):
                path = module.cmd_add("resilient capture")
            self.assertTrue(os.path.exists(path))

    def test_publish_skipped_when_indexing_deferred(self):
        # A deferred index means the note is not yet in the db; publishing then
        # would ship a snapshot missing the note just added. Publish must wait.
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td, publish_path=str(Path(td) / "pub.db"))
            with mock.patch.object(module, "cmd_index",
                                   side_effect=module.EmbedUnavailable("embedder down")), \
                 mock.patch.object(module, "cmd_publish") as pub:
                path = module.cmd_add("deferred capture", publish=True)
            self.assertTrue(os.path.exists(path))
            pub.assert_not_called()

    def test_add_propagates_index_filesystem_errors_without_mislabeling_them(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td)
            stderr = io.StringIO()
            with mock.patch.object(module, "cmd_index",
                                   side_effect=PermissionError("unreadable subtree")), \
                 contextlib.redirect_stderr(stderr):
                with self.assertRaises(PermissionError):
                    module.cmd_add("saved before indexing")
            self.assertEqual(len(list((Path(td) / "notes" / "_inbox").iterdir())), 1)
            self.assertNotIn("embed unavailable", stderr.getvalue())


class RecallDispatchTests(unittest.TestCase):
    def _module(self, td):
        return load_engine(Path(td), {"sources": [{"label": "n", "path": "~/n"}]})

    def test_index_publish_only_when_changed_rebuild_or_snapshot_stale(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td)
            with mock.patch.object(module, "cmd_index", return_value=0) as idx, \
                 mock.patch.object(module, "_snapshot_needs_publish", return_value=False), \
                 mock.patch.object(module, "cmd_publish") as pub:
                module._cli(["index", "--publish"])
                pub.assert_not_called()
                idx.return_value = 3
                module._cli(["index", "--publish"])
                pub.assert_called_once()
            with mock.patch.object(module, "cmd_index", return_value=0), \
                 mock.patch.object(module, "cmd_publish") as pub:
                module._cli(["index", "--rebuild", "--publish"])
                pub.assert_called_once()
            with mock.patch.object(module, "cmd_index", return_value=0), \
                 mock.patch.object(module, "_snapshot_needs_publish", return_value=True), \
                 mock.patch.object(module, "cmd_publish") as pub:
                module._cli(["index", "--publish"])
                pub.assert_called_once()

    def test_add_forwards_every_argument(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td)
            with mock.patch.object(module, "cmd_add") as add:
                module._cli(["add", "some", "fact", "--title", "T", "--source", "chat", "--publish"])
            add.assert_called_once_with("some fact", source="chat", title="T", publish=True)

    def test_add_stdin_preserves_shell_sensitive_multiline_text(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td)
            text = "It's $144 total.\nKeep `literal` and ! unchanged."
            with mock.patch.object(module, "cmd_add") as add, \
                 mock.patch("sys.stdin", io.StringIO(text)):
                module._cli(["add", "--stdin", "--title", "Costs", "--source", "chat"])
            add.assert_called_once_with(text, source="chat", title="Costs", publish=False)

    def test_add_stdin_rejects_positional_text(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td)
            with contextlib.redirect_stderr(io.StringIO()), \
                 self.assertRaises(SystemExit) as raised:
                module._cli(["add", "positional", "--stdin"])
            self.assertEqual(raised.exception.code, 2)

    def test_add_stdin_empty_input_uses_existing_empty_text_error(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td)
            with mock.patch("sys.stdin", io.StringIO("")), \
                 contextlib.redirect_stderr(io.StringIO()), \
                 self.assertRaises(SystemExit) as raised:
                module._cli(["add", "--stdin"])
            self.assertEqual(raised.exception.code, 2)

    def test_vector_flag_reaches_cmd_recall(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td)
            with mock.patch.object(module, "cmd_recall") as rec:
                module._cli(["what", "is", "this", "--vector"])
            rec.assert_called_once_with("what is this", k=5, mode="vector")

    def test_caller_flag_reaches_cmd_recall(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td)
            with mock.patch.object(module, "cmd_recall") as rec:
                module._cli(["what", "is", "this", "--caller", "codex"])
            rec.assert_called_once_with("what is this", k=5, mode=None, caller="codex")

    def test_vector_and_hybrid_together_exit_two(self):
        with tempfile.TemporaryDirectory() as td:
            module = self._module(td)
            with self.assertRaises(SystemExit) as raised:
                module._cli(["q", "--vector", "--hybrid"])
            self.assertEqual(raised.exception.code, 2)


class RecallStatsTests(unittest.TestCase):
    def test_stats_sanitizes_endpoint_and_reports_role_mode(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            db = home / ".recall" / "reader.db"
            module = load_engine(home, {
                "sources": [{"label": "n", "path": "~/n"}],
                "db_path": str(db),
                "retrieval_mode": "hybrid",
                "read_only": True,
                "embed_url": "https://user:secret@embed.example.com:8443/v1/embeddings?token=abc#frag",
            })
            db.touch()
            cur = _RecallCursor(True, [], [], {})
            con = types.SimpleNamespace(cursor=lambda: cur)
            buf = []
            with mock.patch.object(module, "connect", return_value=(con, cur)), \
                 mock.patch("builtins.print", lambda *a, **k: buf.append(" ".join(str(x) for x in a))):
                module.cmd_stats()
            out = "\n".join(buf)
            self.assertIn("role=reader", out)
            self.assertIn("retrieval_mode=hybrid", out)
            self.assertIn("embedder=https://embed.example.com:8443/v1/embeddings", out)
            self.assertNotIn("secret", out)
            self.assertNotIn("token=abc", out)
            self.assertNotIn("frag", out)

    def test_reader_stats_reports_missing_snapshot_without_connecting(self):
        with tempfile.TemporaryDirectory() as td:
            module = load_engine(Path(td), {
                "sources": [{"label": "n", "path": "~/n"}],
                "db_path": "~/.recall/missing.db",
                "read_only": True,
            })
            buf = []
            with mock.patch.object(
                    module, "connect",
                    side_effect=AssertionError("missing snapshot must not connect")), \
                 mock.patch("builtins.print", lambda *a, **k: buf.append(" ".join(str(x) for x in a))):
                module.cmd_stats()
            out = "\n".join(buf)
            self.assertIn("role=reader", out)
            self.assertIn("snapshot=missing", out)
            self.assertIn("files=unavailable", out)


class BenchPathMatchTests(unittest.TestCase):
    def test_benchmark_rows_and_citations_stay_path_matchable(self):
        with tempfile.TemporaryDirectory() as td:
            module = load_engine(Path(td), {"sources": [{"label": "notes", "path": "~/notes"}]})
            # old-style benchmark row: (id, absolute path)
            old_path = "/indexer/notes/career/resume_facts.md"
            self.assertIn("career/resume_facts.md", old_path)
            # engine citation row for the same chunk once `rel` exists
            cite = module._citation("notes", old_path, "career/resume_facts.md")
            self.assertEqual(cite, "notes/career/resume_facts.md")
            match_text = old_path + "\n" + cite
            self.assertIn("career/resume_facts.md", match_text)
            # pre-rel row still matches via the home-relative fallback
            home_row = os.path.join(module.HOME, "notes", "career", "resume_facts.md")
            fallback = module._citation("notes", home_row, None)
            self.assertIn("career/resume_facts.md", fallback)


def _fake_repo(root: Path, engine_body: str) -> Path:
    eng_dir = root / "tools" / "recall"
    eng_dir.mkdir(parents=True)
    (eng_dir / "recall.py").write_text(engine_body, encoding="utf-8")
    return root


_ENGINE_MAIN = (
    "import sys\n"
    "def cmd_recall(*a, **k):\n"
    "    return 'engine-ok'\n"
    "SENTINEL = 42\n"
    "if __name__ == '__main__':\n"
    "    sys.stderr.write('ENGINE MAIN argv=%r\\n' % (sys.argv,))\n"
)


class LauncherMainTests(unittest.TestCase):
    def _run_main(self, home: Path, repo: Path, argv=("stats",), extra_env=None):
        env = {"HOME": str(home), "AGENT_RULES_HOME": str(repo)}
        env.update(extra_env or {})
        err = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(sys, "argv", ["recall.py", *argv]), \
             contextlib.redirect_stderr(err), \
             contextlib.redirect_stdout(io.StringIO()):
            runpy.run_path(str(LAUNCHER), run_name="__main__")
        return err.getvalue()

    def test_missing_engine_exits_two_with_path(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "empty-repo"
            home.mkdir()
            repo.mkdir()
            err = io.StringIO()
            with mock.patch.dict(os.environ, {"HOME": str(home), "AGENT_RULES_HOME": str(repo)}, clear=True), \
                 mock.patch.object(sys, "argv", ["recall.py", "stats"]), \
                 contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit) as raised:
                    runpy.run_path(str(LAUNCHER), run_name="__main__")
            self.assertEqual(raised.exception.code, 2)
            self.assertIn(str(repo / "tools" / "recall" / "recall.py"), err.getvalue())

    def test_reexecs_under_recall_venv_when_present(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = _fake_repo(Path(td) / "repo", _ENGINE_MAIN)
            venv_py = home / ".recall" / ".venv" / "bin" / "python3"
            venv_py.parent.mkdir(parents=True)
            venv_py.write_text("#!/bin/sh\n", encoding="utf-8")
            with mock.patch("os.execv") as execv:
                self._run_main(home, repo, argv=("index", "--publish"))
            execv.assert_called_once()
            called_py, call_argv = execv.call_args[0]
            self.assertEqual(called_py, str(venv_py))
            self.assertEqual(call_argv[1:], [str(repo / "tools" / "recall" / "recall.py"),
                                             "index", "--publish"])

    def test_reexecs_even_when_venv_python_is_symlink_to_base(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = _fake_repo(Path(td) / "repo", _ENGINE_MAIN)
            bindir = home / ".recall" / ".venv" / "bin"
            bindir.mkdir(parents=True)
            (bindir / "python3").symlink_to(sys.executable)  # venv python -> base
            with mock.patch("os.execv") as execv:
                self._run_main(home, repo)
            execv.assert_called_once()

    def test_no_recursion_when_prefix_is_recall_venv(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = _fake_repo(Path(td) / "repo", _ENGINE_MAIN)
            venv_root = home / ".recall" / ".venv"
            (venv_root / "bin").mkdir(parents=True)
            (venv_root / "bin" / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
            with mock.patch("os.execv") as execv, \
                 mock.patch.object(sys, "prefix", str(venv_root)):
                err = self._run_main(home, repo)
            execv.assert_not_called()
            self.assertIn("ENGINE MAIN", err)  # ran the engine in-process instead

    def test_agent_rules_home_selects_engine_root(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            home.mkdir()
            repo = _fake_repo(Path(td) / "custom", _ENGINE_MAIN)
            with mock.patch("os.execv"):
                err = self._run_main(home, repo)
            self.assertIn("ENGINE MAIN", err)


class LauncherImportTests(unittest.TestCase):
    def test_import_exports_engine_namespace_without_running_cli(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            home.mkdir()
            repo = _fake_repo(Path(td) / "repo", _ENGINE_MAIN)
            name = f"launcher_test_{uuid.uuid4().hex}"
            spec = importlib.util.spec_from_file_location(name, LAUNCHER)
            module = importlib.util.module_from_spec(spec)
            err = io.StringIO()
            with mock.patch.dict(os.environ,
                                 {"HOME": str(home), "AGENT_RULES_HOME": str(repo)}, clear=True), \
                 contextlib.redirect_stderr(err):
                assert spec.loader is not None
                spec.loader.exec_module(module)
            self.assertEqual(module.cmd_recall(), "engine-ok")
            self.assertEqual(module.SENTINEL, 42)
            self.assertNotIn("ENGINE MAIN", err.getvalue())


class RecallExcludeDirsTests(unittest.TestCase):
    """`exclude_dirs` keeps unreviewed/transient subtrees out of the corpus so they
    stop out-ranking canonical pages. Entries are source-relative path prefixes."""

    @staticmethod
    def _corpus(root: Path):
        for rel in (
            "01_profile",
            "00_inbox",
            "00_inbox/_reports",
            "00_inbox/_reports/2026/q3",
            "00_inbox/_capture_queue",
            "00_inbox/_reportsmith",
            "_inbox",
        ):
            (root / rel).mkdir(parents=True, exist_ok=True)
        for rel in (
            "01_profile/now.md",
            "00_inbox/capture.md",
            "00_inbox/_reports/heartbeat.md",
            "00_inbox/_reports/2026/q3/deep.md",
            "00_inbox/_capture_queue/session.md",
            "00_inbox/_reportsmith/keepme.md",
            "_inbox/added.md",
        ):
            (root / rel).write_text("body", encoding="utf-8")

    def _indexed(self, exclude_dirs, td):
        home = Path(td)
        root = home / "notes"
        root.mkdir()
        self._corpus(root)
        config = {"sources": [{"label": "notes", "path": str(root)}]}
        if exclude_dirs is not None:
            config["exclude_dirs"] = exclude_dirs
        module = load_engine(home, config)
        return sorted(
            os.path.relpath(path, root).replace(os.sep, "/")
            for _, _, path in module.iter_files()
        )

    def test_relative_path_prefix_excludes_that_subtree_only(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(
                self._indexed(["00_inbox/_reports"], td),
                ["00_inbox/_capture_queue/session.md",
                 "00_inbox/_reportsmith/keepme.md",
                 "00_inbox/capture.md",
                 "01_profile/now.md",
                 "_inbox/added.md"],
            )

    def test_trailing_and_leading_slashes_are_normalized(self):
        for entry in ("00_inbox/_reports/", "/00_inbox/_reports", "./00_inbox/_reports//"):
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as td:
                indexed = self._indexed([entry], td)
                self.assertNotIn("00_inbox/_reports/heartbeat.md", indexed)
                self.assertIn("00_inbox/capture.md", indexed)

    def test_nested_directories_under_an_excluded_prefix_are_pruned(self):
        with tempfile.TemporaryDirectory() as td:
            indexed = self._indexed(["00_inbox/_reports"], td)
            self.assertNotIn("00_inbox/_reports/2026/q3/deep.md", indexed)

    def test_a_descendant_path_matches_the_prefix_directly(self):
        """The walk prunes at the parent, so nesting must be pinned on the
        predicate itself: any depth under an excluded prefix is excluded, and a
        parent of one is not."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = home / "notes"
            root.mkdir()
            module = load_engine(home, {
                "sources": [{"label": "notes", "path": str(root)}],
                "exclude_dirs": ["00_inbox/_reports"],
            })
            self.assertTrue(module._is_excluded_dir(("00_inbox", "_reports")))
            self.assertTrue(module._is_excluded_dir(("00_inbox", "_reports", "2026")))
            self.assertTrue(
                module._is_excluded_dir(("00_inbox", "_reports", "2026", "q3")))
            self.assertFalse(module._is_excluded_dir(("00_inbox",)))
            self.assertFalse(module._is_excluded_dir(("00_inbox", "_reportsmith")))

    def test_prefix_matches_whole_segments_not_string_prefixes(self):
        """`_reports` must not swallow the sibling `_reportsmith`."""
        with tempfile.TemporaryDirectory() as td:
            indexed = self._indexed(["00_inbox/_reports"], td)
            self.assertIn("00_inbox/_reportsmith/keepme.md", indexed)

    def test_multiple_prefixes_including_a_top_level_one(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(
                self._indexed(
                    ["00_inbox/_reports", "00_inbox/_capture_queue", "_inbox"], td),
                ["00_inbox/_reportsmith/keepme.md",
                 "00_inbox/capture.md",
                 "01_profile/now.md"],
            )

    def test_default_is_no_directory_prefix_exclusions(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertIn("00_inbox/_reports/heartbeat.md", self._indexed(None, td))

    def test_constitution_dirs_stay_excluded_at_any_depth(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = home / "notes"
            (root / "06_goals" / "_scratch").mkdir(parents=True)
            (root / "06_goals" / "_scratch" / "junk.md").write_text("x", encoding="utf-8")
            (root / "06_goals" / "plan.md").write_text("x", encoding="utf-8")
            module = load_engine(home, {
                "sources": [{"label": "notes", "path": str(root)}],
                "exclude_dirs": ["00_inbox/_reports"],
            })
            self.assertEqual(
                [Path(path).name for _, _, path in module.iter_files()], ["plan.md"])

    def test_exclusion_is_relative_to_each_source_root(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            first, second = home / "vault", home / "mem"
            for base in (first, second):
                (base / "00_inbox" / "_reports").mkdir(parents=True)
                (base / "00_inbox" / "_reports" / "r.md").write_text("x", encoding="utf-8")
                (base / "keep.md").write_text("x", encoding="utf-8")
            module = load_engine(home, {
                "sources": [{"label": "vault", "path": str(first)},
                            {"label": "mem", "path": str(second)}],
                "exclude_dirs": ["00_inbox/_reports"],
            })
            self.assertEqual(
                sorted(Path(path).name for _, _, path in module.iter_files()),
                ["keep.md", "keep.md"])

    def test_invalid_exclude_dirs_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                load_engine(Path(td), {
                    "sources": [{"label": "notes", "path": "~/notes"}],
                    "exclude_dirs": "00_inbox/_reports",
                })


class RecallIncludeDirsTests(unittest.TestCase):
    """`include_dirs` re-admits specific `_archive` folders that the hard-coded
    name rule would prune. Entries are exact source-relative paths."""

    @staticmethod
    def _corpus(root: Path):
        for rel in (
            "keep.md",
            "projects/acme/_archive/debrief.md",
            "projects/acme/_archive/2025/q4.md",
            "projects/acme/_archive/_scratch/junk.md",
            "projects/acme/_archive/old/_archive/deeper.md",
            "projects/other/_archive/closed.md",
        ):
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text("body", encoding="utf-8")

    def _indexed(self, td, **config):
        home = Path(td)
        root = home / "notes"
        root.mkdir()
        self._corpus(root)
        module = load_engine(home, {"sources": [{"label": "notes", "path": str(root)}], **config})
        return sorted(
            os.path.relpath(path, root).replace(os.sep, "/")
            for _, _, path in module.iter_files()
        )

    def test_default_keeps_every_archive_out(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(self._indexed(td), ["keep.md"])

    def test_listed_archive_is_indexed_and_nothing_else(self):
        """Its plain subfolders come along; other archives, and hard-coded names
        nested inside it, stay out."""
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(
                self._indexed(td, include_dirs=["projects/acme/_archive/"]),
                ["keep.md",
                 "projects/acme/_archive/2025/q4.md",
                 "projects/acme/_archive/debrief.md"],
            )

    def test_exclude_dirs_wins_over_include_dirs(self):
        for exclude in (["projects/acme"], ["projects/acme/_archive"]):
            with self.subTest(exclude=exclude), tempfile.TemporaryDirectory() as td:
                self.assertEqual(
                    self._indexed(td, include_dirs=["projects/acme/_archive"],
                                  exclude_dirs=exclude),
                    ["keep.md"],
                )

    def test_invalid_include_dirs_are_rejected_by_name(self):
        for bad in ("projects/acme/_archive",          # not a list
                    ["projects/acme"],                 # not an archive
                    ["_scratch"],                      # constitution rule, never re-admitted
                    ["notes/_scratch/_archive"],       # unreachable below a pruned folder
                    ["../elsewhere/_archive"],
                    ["/"]):
            with self.subTest(bad=bad), tempfile.TemporaryDirectory() as td:
                with self.assertRaisesRegex(ValueError, "include_dirs"):
                    load_engine(Path(td), {
                        "sources": [{"label": "notes", "path": "~/notes"}],
                        "include_dirs": bad,
                    })
