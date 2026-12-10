"""Tests for custom_components.hass_datapoints.bumps."""

from __future__ import annotations

from custom_components.hass_datapoints.bumps import (
    counter_bumps,
    default_threshold,
    detect_mode,
    find_bumps,
    level_bumps,
)

MIN = 60_000


def _at(minute: float) -> float:
    return minute * MIN


class DescribeDetectMode:
    def test_GIVEN_total_increasing_state_class_WHEN_detected_THEN_counter(self):
        assert detect_mode({"state_class": "total_increasing"}) == "counter"

    def test_GIVEN_gas_device_class_WHEN_detected_THEN_counter(self):
        assert detect_mode({"device_class": "gas"}) == "counter"

    def test_GIVEN_power_sensor_WHEN_detected_THEN_level(self):
        assert (
            detect_mode({"device_class": "power", "state_class": "measurement"})
            == "level"
        )


class DescribeCounterBumps:
    def test_GIVEN_shower_steps_on_gas_meter_WHEN_scanned_THEN_one_bump_with_total(
        self,
    ):
        points = [
            [_at(0), 1000],
            [_at(20), 1000],
            [_at(21), 1002],
            [_at(24), 1007],
            [_at(28), 1012],
            [_at(33), 1018],
            [_at(60), 1018],
        ]
        (bump,) = counter_bumps(points, gap_minutes=5)
        assert bump["start"] == _at(20)
        assert bump["end"] == _at(33)
        assert bump["amount"] == 18

    def test_GIVEN_two_uses_far_apart_WHEN_scanned_THEN_two_bumps(self):
        points = [
            [_at(0), 10],
            [_at(1), 11],
            [_at(2), 12],
            [_at(60), 12],
            [_at(61), 15],
        ]
        bumps = counter_bumps(points, gap_minutes=5)
        assert [b["amount"] for b in bumps] == [2, 3]

    def test_GIVEN_meter_reset_WHEN_scanned_THEN_decrease_is_not_usage(self):
        points = [[_at(0), 500], [_at(1), 501], [_at(2), 0], [_at(3), 2]]
        (bump,) = counter_bumps(points, gap_minutes=5)
        assert bump["amount"] == 3

    def test_GIVEN_flat_meter_WHEN_scanned_THEN_no_bumps(self):
        points = [[_at(0), 5], [_at(10), 5], [_at(20), 5]]
        assert counter_bumps(points) == []

    def test_GIVEN_unsorted_and_bad_points_WHEN_scanned_THEN_they_are_cleaned(self):
        points = [[_at(2), 12], ["x", 1], [_at(0), 10], [_at(1), float("nan")]]
        (bump,) = counter_bumps(points, gap_minutes=5)
        assert bump["amount"] == 2


class DescribeLevelBumps:
    def test_GIVEN_power_spike_WHEN_scanned_THEN_bump_has_peak_and_energy(self):
        points = [[_at(m), 100] for m in range(0, 30)]
        points += [[_at(m), 2100] for m in range(30, 60)]
        points += [[_at(m), 100] for m in range(60, 120)]
        (bump,) = level_bumps(points)
        assert bump["start"] == _at(30)
        assert bump["end"] == _at(60)
        assert bump["peak"] == 2100
        # 2000 W above baseline for half an hour is 1000 Wh.
        assert round(bump["amount"]) == 1000

    def test_GIVEN_explicit_threshold_WHEN_scanned_THEN_it_is_used(self):
        points = [[_at(m), 50 if m % 10 else 80] for m in range(0, 60)]
        bumps = level_bumps(points, threshold=70, gap_minutes=1)
        assert len(bumps) == 6
        assert all(b["threshold"] == 70 for b in bumps)

    def test_GIVEN_steady_noise_WHEN_threshold_derived_THEN_it_sits_above_baseline(
        self,
    ):
        baseline, threshold = default_threshold([100, 101, 99, 100, 102])
        assert baseline == 100
        assert threshold >= 125

    def test_GIVEN_single_point_WHEN_scanned_THEN_no_bumps(self):
        assert level_bumps([[_at(0), 5]]) == []


class DescribeFindBumps:
    def test_GIVEN_around_time_WHEN_found_THEN_nearest_bump_comes_first(self):
        points = [
            [_at(0), 0],
            [_at(1), 10],
            [_at(100), 10],
            [_at(101), 12],
        ]
        bumps = find_bumps(points, "counter", around_ms=_at(99))
        assert bumps[0]["amount"] == 2
        assert bumps[0]["duration_minutes"] == 1.0

    def test_GIVEN_no_around_time_WHEN_found_THEN_largest_bump_comes_first(self):
        points = [
            [_at(0), 0],
            [_at(1), 10],
            [_at(100), 10],
            [_at(101), 12],
        ]
        bumps = find_bumps(points, "counter")
        assert [b["amount"] for b in bumps] == [10, 2]


class DescribeCounterBumpsSparseReadings:
    def test_GIVEN_change_only_history_with_long_quiet_spell_WHEN_scanned_THEN_two_bumps(
        self,
    ):
        # Home Assistant only records a meter reading when it changes, so the
        # quiet spell between the two uses has no readings at all.
        points = [
            [_at(0), 100],
            [_at(2), 101],
            [_at(4), 102],
            [_at(6), 103],
            [_at(190), 104],
            [_at(192), 105],
            [_at(194), 106],
        ]
        bumps = counter_bumps(points, gap_minutes=5)
        assert [(b["start"], b["end"], b["amount"]) for b in bumps] == [
            (_at(0), _at(6), 3),
            (_at(190), _at(194), 3),
        ]

    def test_GIVEN_increase_after_a_long_gap_WHEN_scanned_THEN_it_starts_a_new_bump(
        self,
    ):
        points = [[_at(0), 0], [_at(1), 2], [_at(9), 10], [_at(10), 11]]
        bumps = counter_bumps(points, gap_minutes=5)
        assert [(b["start"], b["end"], b["amount"]) for b in bumps] == [
            (_at(0), _at(1), 2),
            (_at(9), _at(10), 9),
        ]


class DescribeLevelBumpsAcrossGaps:
    def test_GIVEN_reading_then_unavailable_gap_WHEN_scanned_THEN_bump_stops_at_gap(
        self,
    ):
        points = [
            [_at(0), 0],
            [_at(10), 0],
            [_at(20), 2000],
            [_at(25), None],
            [_at(385), 0],
            [_at(400), 0],
        ]
        (bump,) = level_bumps(points)
        assert bump["start"] == _at(20)
        assert bump["end"] == _at(25)
        assert round(bump["amount"], 1) == round(2000 * 5 / 60, 1)


class DescribeCounterBumpsGlitch:
    def test_GIVEN_meter_glitches_to_zero_and_back_WHEN_scanned_THEN_only_real_usage_counts(
        self,
    ):
        points = [[_at(0), 1000], [_at(1), 0], [_at(2), 1000.5]]
        (bump,) = counter_bumps(points, gap_minutes=5)
        assert bump["amount"] == 0.5

    def test_GIVEN_real_reset_WHEN_scanned_THEN_usage_after_reset_counts(self):
        points = [[_at(0), 1000], [_at(1), 0], [_at(2), 3]]
        (bump,) = counter_bumps(points, gap_minutes=5)
        assert bump["amount"] == 3


class DescribeDetectModeStateClass:
    def test_GIVEN_measurement_state_class_with_volume_device_class_WHEN_detected_THEN_level(
        self,
    ):
        assert (
            detect_mode({"device_class": "volume", "state_class": "measurement"})
            == "level"
        )

    def test_GIVEN_device_class_without_state_class_WHEN_detected_THEN_counter(self):
        assert detect_mode({"device_class": "water"}) == "counter"
