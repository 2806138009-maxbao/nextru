"""Search index change tracking: a write re-indexes only the objects it touched, whichever
connection wrote it, and the result is exactly what a full rebuild would produce."""

from __future__ import annotations

import json
import unittest

from helpers import tempfile_mkdtemp  # noqa: F401  (also puts src/ on sys.path)

from nexus import search as si
from nexus.db import connect, init_schema
from nexus.native import NativeDocs
from test_native_v0 import SCOPE, SPEC, fresh_db


def rows(conn) -> list[tuple]:
    return sorted(tuple("" if v is None else str(v) for v in r) for r in conn.execute(
        "SELECT body, kind, item_id, object_id, scope, source_ref_id, anchor FROM search_index"))


def add_obs(conn, oid: str, obs_id: str, text: str, dimension: str = "document_paragraph") -> None:
    conn.execute("INSERT INTO observations(observation_id, object_id, dimension, statement, stance, detail,"
                 " source_ref_ids, created_at) VALUES (?,?,?,?, 'CASE', ?, '[\"ref-m1\"]', '2026-11-29')",
                 (obs_id, oid, dimension, text, json.dumps({"anchor": f"h0.{obs_id}"})))


class IncrementalIndexTests(unittest.TestCase):

    def setUp(self) -> None:
        self.path = fresh_db()
        self.conn = connect(self.path)
        init_schema(self.conn)
        add_obs(self.conn, "doc/mirror1", "o1", "Imported paragraph about lumen cadence.")
        self.docs = NativeDocs(self.conn)
        self.doc = self.docs.create(SCOPE, SPEC)["doc_id"]
        self.assertEqual(si.ensure_index(self.conn), -1)         # first search: one full build

    def tearDown(self) -> None:
        self.conn.close()

    def assert_matches_full_rebuild(self) -> None:
        incremental = rows(self.conn)
        si.rebuild(self.conn)
        self.assertEqual(incremental, rows(self.conn))

    def test_unchanged_database_does_no_work(self) -> None:
        self.assertEqual(si.ensure_index(self.conn), 0)
        self.assertFalse(self.conn.in_transaction)

    def test_a_write_reindexes_only_the_touched_object(self) -> None:
        add_obs(self.conn, "doc/mirror1", "o2", "Zephyrion appears in one new paragraph.")
        self.assertEqual(si.ensure_index(self.conn), 1)
        self.assertEqual(si.ensure_index(self.conn), 0)
        hits = si.search(self.conn, "Zephyrion", SCOPE)["hits"]
        self.assertEqual([h["item_id"] for h in hits], ["o2"])

    def test_writes_from_another_connection_are_seen(self) -> None:
        other = connect(self.path)
        other.execute("UPDATE objects SET display_name = 'Quillfeather mirror' WHERE object_id = 'doc/mirror1'")
        other.close()
        self.assertTrue(any(h["object_id"] == "doc/mirror1"
                            for h in si.search(self.conn, "Quillfeather", SCOPE)["hits"]))
        self.assert_matches_full_rebuild()

    def test_relation_evidence_does_not_mark_anything(self) -> None:
        add_obs(self.conn, "doc/mirror1", "ev1", "quoted evidence", dimension="relation_evidence")
        self.assertEqual(si.ensure_index(self.conn), 0)

    def test_mixed_writes_match_a_full_rebuild(self) -> None:
        c = self.conn
        add_obs(c, "doc/mirror1", "o3", "Another paragraph, later deleted.")
        c.execute("DELETE FROM observations WHERE observation_id = 'o1'")
        c.execute("UPDATE aspects SET is_current = 0 WHERE version_id = 'a1'")
        c.execute("INSERT INTO aspects(version_id, object_id, name, payload, schema_version, lifecycle,"
                  " verification, revision, is_current, source_ref_id, updated_at) VALUES"
                  " ('a2','doc/mirror1','content','{\"summary\": \"wavelet cadence\"}','1','CURRENT',"
                  "'VERIFIED',2,1,'ref-m1','2026-11-29')")
        c.execute("INSERT INTO objects VALUES ('ent/x','entity','Lumenwright',?, '2026-11-29')", (SCOPE,))
        c.execute("INSERT INTO entity_aliases(alias_norm, scope, object_id, alias) VALUES"
                  " ('lw', ?, 'ent/x', 'LW-alias')", (SCOPE,))
        c.execute("INSERT INTO aspects(version_id, object_id, name, payload, schema_version, lifecycle,"
                  " verification, revision, is_current, updated_at) VALUES"
                  " ('e1','ent/x','entity','{}','1','CURRENT','DISPUTED',1,1,'2026-11-29')")
        rev = c.execute("SELECT current_revision FROM native_documents WHERE doc_id = ?",
                        (self.doc,)).fetchone()[0]
        self.docs.edit(self.doc, rev, [], title="Renamed native doc")
        second = self.docs.create(SCOPE, {"title": "Second doc", "children": ["body text two"]})["doc_id"]
        self.docs.archive(second, True)
        self.assertGreater(si.ensure_index(c), 0)
        self.assert_matches_full_rebuild()

    def test_deleting_the_fingerprint_forces_a_full_rebuild(self) -> None:
        self.conn.execute("DELETE FROM search_meta WHERE key = 'fingerprint'")
        self.assertEqual(si.ensure_index(self.conn), -1)
        self.assertEqual(si.ensure_index(self.conn), 0)

    def test_index_update_is_one_transaction(self) -> None:
        """Other connections see the old index or the new one, never a half-built one."""
        add_obs(self.conn, "doc/mirror1", "o4", "Half-built check paragraph.")
        statements: list[str] = []
        self.conn.set_trace_callback(statements.append)
        si.ensure_index(self.conn)
        self.conn.set_trace_callback(None)
        self.assertEqual([s for s in statements if s in ("BEGIN IMMEDIATE", "COMMIT")],
                         ["BEGIN IMMEDIATE", "COMMIT"])


if __name__ == "__main__":
    unittest.main()
