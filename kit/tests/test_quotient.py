import unittest

from sumqa.quotient import Components, weak_groups


class CliqueTests(unittest.TestCase):
    def test_property_chain_merges_independent_of_pair_order(self):
        for pairs in ([("p", "q"), ("r", "s"), ("r", "q")],
                      [("q", "r"), ("s", "r"), ("q", "p")]):
            components = Components()
            for a, b in pairs:
                components.unite(a, b)
            self.assertEqual([components.root(p) for p in "pqrs"], ["p"] * 4)

    def test_weak_closure_requires_a_nonempty_direction_and_protects_vocabulary(self):
        groups = weak_groups([("p","",""), ("p","q",""), ("","q",""), ("q","",""),
                              ("","",""), ("","",""), ("p","q","urn:Class")])
        self.assertEqual(groups[0], groups[2])
        self.assertNotEqual(groups[0], groups[3])  # incoming q vs outgoing q
        self.assertEqual(groups[4], groups[5])
        self.assertEqual(len(set(groups)), 4)
