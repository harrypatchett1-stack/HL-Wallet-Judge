import unittest

from wallet_judge.scoring.repeatability import classify, repeatability_from_months


class Examples(unittest.TestCase):
    """The worked examples in the design doc, approved by Harry."""

    def test_examples(self):
        cases = {
            (4, 3, 5, -1, 2, 3): "sustained",
            (40, -2, 1, -3, 1, -1): "one_month_driven",
            (-5, 2, -4, -6, 1, -3): "negative",
            (12, -10, 15, 9, -14, 11): "volatile",
            (3, -2, 2, -1, 1, -2): "one_month_driven",
            (3, -1, 3, -1, 3, -1): "mixed",
        }
        for vals, label in cases.items():
            with self.subTest(vals=vals):
                self.assertEqual(classify(vals).label, label)

    def test_details(self):
        r = classify((3, -2, 2, -1, 1, -2))
        self.assertAlmostEqual(r.mean_ex_best_pct, -0.4)
        self.assertEqual(classify((4, 3, 5, -1, 2, 3)).median_positive_pct, 3)

    def test_insufficient_and_count_shown(self):
        r = classify((5, 5, 5, 5, 5))
        self.assertEqual((r.label, r.calculable_months), ("insufficient", 5))
        self.assertIn("not a prediction", r.disclaimer)

    def test_only_calculable_months_used(self):
        months = [{"impact_pct": v, "fills": 1, "impact_status": "ok"} for v in (4, 3, 5, -1, 2, 3)]
        months += [{"impact_pct": None, "fills": 3, "impact_status": "equity_unavailable"},
                   {"impact_pct": None, "fills": 0, "impact_status": "no_trades"}]
        months[0]["impact_status"] = "approximate"
        r = repeatability_from_months(months)
        self.assertEqual((r.label, r.calculable_months, r.approximate_months), ("sustained", 6, 1))


if __name__ == "__main__":
    unittest.main()
