"""Check temporal sampling with changing fixture and circulation requests."""

import unittest

import numpy as np
import pandas as pd

from thapps.inputs import sample_patterns


def changing_patterns():
    # L/min here makes expected values readable; sample_patterns receives SI.
    return (
        pd.DataFrame(
            {"B1": [0, 6, 0, 3, 0], "P_CIRC": [2, 2, 0, 0, 2]},
            index=pd.Index([0, 5, 10, 15, 20], name="time_s"),
            dtype=float,
        )
        / 60000
    )


class PatternChecks(unittest.TestCase):
    def test_finer_grid_repeats_values_and_changes_exactly_at_timestamp(self):
        result = sample_patterns(changing_patterns(), 1, 20, note=None)
        self.assertEqual(list(result.flows.index), list(range(21)))
        np.testing.assert_allclose(result.flows.loc[0:4, "B1"], 0)
        np.testing.assert_allclose(result.flows.loc[5:9, "B1"] * 60000, 6)
        self.assertEqual(result.flows.loc[10, "B1"], 0)
        self.assertEqual(result.source_times_s.loc[9], 5)
        self.assertEqual(result.source_times_s.loc[10], 10)

    def test_coarser_grid_uses_previous_rows_not_interval_averages(self):
        result = sample_patterns(changing_patterns(), 10, 20, note=None)
        np.testing.assert_allclose(result.flows["B1"], [0, 0, 0])
        np.testing.assert_allclose(result.flows["P_CIRC"] * 60000, [2, 0, 2])
        self.assertEqual(list(result.source_times_s), [0, 10, 20])

    def test_seven_second_grid_uses_previous_value_and_exact_final_time(self):
        result = sample_patterns(changing_patterns(), 7, 21, note=None)
        self.assertEqual(list(result.flows.index), [0, 7, 14, 21])
        self.assertEqual(list(result.source_times_s), [0, 5, 10, 20])
        np.testing.assert_allclose(result.flows["B1"] * 60000, [0, 6, 0, 0])
        np.testing.assert_allclose(result.flows["P_CIRC"] * 60000, [2, 2, 0, 2])

    def test_short_final_interval_does_not_extend_simulation(self):
        result = sample_patterns(changing_patterns(), 7, 20, note=None)
        self.assertEqual(list(result.flows.index), [0, 7, 14, 20])
        np.testing.assert_array_equal(result.step_durations_s, [7, 7, 6])
        self.assertEqual(result.source_times_s.iloc[-1], 20)

    def test_irregular_workbook_times_use_same_rule(self):
        patterns = pd.DataFrame({"S1": [0, 1e-4, 0]}, index=[0, 2.5, 11])
        result = sample_patterns(patterns, 3, 12, note=None)
        self.assertEqual(list(result.source_times_s), [0, 2.5, 2.5, 2.5, 11])
        np.testing.assert_allclose(result.flows["S1"], [0, 1e-4, 1e-4, 1e-4, 0])

    def test_one_row_and_end_of_workbook_hold_last_without_wrapping(self):
        for patterns in [changing_patterns().iloc[:1], changing_patterns()]:
            with self.subTest(rows=len(patterns)):
                result = sample_patterns(patterns, 5, 30, note=None)
                np.testing.assert_allclose(result.flows.iloc[-1], patterns.iloc[-1])
                self.assertEqual(result.source_times_s.iloc[-1], patterns.index[-1])
                self.assertTrue(any("do not repeat" in n for n in result.notes))

    def test_zero_duration_is_a_snapshot_and_source_data_is_unchanged(self):
        patterns = changing_patterns()
        original = patterns.copy(deep=True)
        result = sample_patterns(patterns, 5, 0, note=None)
        self.assertEqual(list(result.flows.index), [0])
        self.assertEqual(len(result.step_durations_s), 0)
        result.flows.iloc[0, 0] = 999
        pd.testing.assert_frame_equal(patterns, original)

    def test_console_notes_report_mismatch_but_matching_grid_is_quiet(self):
        printed = []
        result = sample_patterns(changing_patterns(), 7, 20, note=printed.append)
        self.assertTrue(printed)
        self.assertTrue(all(message.startswith("NOTE: ") for message in printed))
        self.assertEqual(len(printed), len(result.notes))
        printed.clear()
        result = sample_patterns(changing_patterns(), 5, 20, note=printed.append)
        self.assertEqual(result.notes, ())
        self.assertEqual(printed, [])

    def test_invalid_timesteps_and_durations_are_rejected(self):
        for step, duration in [
            (0, 10),
            (-1, 10),
            (1.5, 10),
            (True, 10),
            (5, -1),
            (5, 1.5),
            (5, np.nan),
        ]:
            with self.subTest(step=step, duration=duration):
                with self.assertRaises(ValueError):
                    sample_patterns(changing_patterns(), step, duration, note=None)

    def test_invalid_pattern_times_and_flows_are_rejected(self):
        bad = [
            pd.DataFrame({"B1": [1, 2]}, index=[1, 5]),
            pd.DataFrame({"B1": [1, 2]}, index=[0, 0]),
            pd.DataFrame({"B1": [1, 2, 3]}, index=[0, 10, 5]),
            pd.DataFrame({"B1": [1, np.nan]}, index=[0, 5]),
            pd.DataFrame({"B1": [1, -1]}, index=[0, 5]),
            pd.DataFrame(),
        ]
        for patterns in bad:
            with self.subTest(patterns=patterns):
                with self.assertRaises(ValueError):
                    sample_patterns(patterns, 5, 10, note=None)


if __name__ == "__main__":
    unittest.main()
