import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from goydik.adapters.database import JokeStore
from goydik.domain.jokes import Identity


class JokeContextTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = JokeStore(Path(tmp.name) / "test.sqlite3", seed=None)
        self.store.initialize()
        self.sender = Identity("Олег", "first_user", 1)
        self.other = Identity("Вася", "other_user", 2)
        self.joke = self.store.add(self.sender, "Первый")
        self.store.add(self.other, "Второй")

    def test_reads_use_two_statements(self):
        connect = sqlite3.connect
        statements = []

        def trace(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        with patch("sqlite3.connect", trace):
            for mentions in [[], [self.sender]]:
                statements.clear()
                result = self.store.context_details("привет", mentions, sender=self.sender)
                self.assertIn("Первый", result.text)
                self.assertNotIn("Второй", result.text)
                self.assertEqual(len(statements), 2)

    def test_identity_priority_and_reassigned_username(self):
        changed = Identity("Олег", "other_user", 1)
        stranger = Identity("Коля", "first_user", 3)
        for user in (stranger, changed):
            for mentions in ([], [user]):
                result = self.store.context_details("привет", mentions, sender=user)
                self.assertEqual(result.personal_count, int(user == changed))
                self.assertNotIn("Второй", result.text)
        self.assertIn("Второй", self.store.context("Олег", [self.other], sender=self.sender))

    def test_alias_changes_and_ambiguous_names(self):
        def lookup():
            return self.store.context_details("где ЛЁХА?", sender=self.other).person

        self.assertIn("Вася", lookup())
        self.store.add_alias(self.sender, "Леха")
        self.assertIn("Олег", lookup())
        self.store.add_alias(self.other, "Леха")
        self.assertIn("Вася", lookup())
        self.store.add_alias(self.sender, "Леха большой")
        self.assertIn("Первый", self.store.context("Лёха большой!", sender=self.other))

    def test_independent_limits_and_priority(self):
        for i in range(15):
            self.store.add("Олег", f"личное #{i}")
            self.store.add(None, f"общее #{i}")
        self.store.set_priority(self.joke, 5)
        result = self.store.context_details("Олег")
        self.assertEqual((result.personal_count, result.common_count), (12, 8))
        self.assertLess(result.text.index("Первый"), result.text.index("личное #14"))
        self.assertLess(result.text.index("общее #14"), result.text.index("общее #13"))
        self.assertNotIn("общее #6", result.text)
        self.store.delete(self.joke)
        self.assertNotIn("Первый", self.store.context("Олег"))
        result = self.store.context_details("неизвестный")
        self.assertEqual((result.personal_count, result.common_count), (0, 8))

    def test_existing_database_is_reused_and_aliases_survive_restart(self):
        self.store.add_alias(self.sender, "Капитан")
        reopened = JokeStore(self.store.path)
        reopened.initialize()
        self.assertIn("Первый", reopened.context("Капитан"))
        self.assertEqual(len(reopened.list_people()[0]), 2)
        self.assertEqual(reopened.get(self.joke)["body"], "Первый")
