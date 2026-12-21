"""Editable choices for school feasibility, assessment and energy comparisons.

The physical network, initial temperatures, outlet targets and timed demands
are defined in the INP and workbooks. The network determines the link roles.
"""

from pathlib import Path

# ==========================================================================
# Study clock, scenarios and design criteria
# ==========================================================================

SCHOOL = Path(__file__).resolve().parent
CASES = ("S0", "S1", "S2", "S3", "S4X", "S5X", "S6X")
PHASES = ("circulation_only", "max_hot", "max_cold")
ASSESSMENT_START = "Thursday 06:00"
FIVE_DAYS_S = 432000
CHECK_SECONDS = 1800
# B = washbasin tap, S = shower, T = WC cistern.
MINIMUM_PRESSURE_KPA = {"B": 170, "S": 100, "T": 100}
# Project criteria in m/s. Adjust the limits or the material/role mapping
# when adapting the example. The thermal solver does not prescribe these limits.
VELOCITY_LIMITS_M_S = {
    "cold_copper": 2.0,
    "hot_copper": 1.5,
    "intermittent_cold": 4.0,
    "mixed_pex": 4.0,
    "mixed_washbasin": 2.5,
    "return": 1.0,
}
VELOCITY_CATEGORIES = {
    ("cu", "cold_main"): "cold_copper",
    ("cu", "mixer_feed"): "cold_copper",
    ("cu", "heater_feed"): "cold_copper",
    ("cu", "cold_terminal"): "intermittent_cold",
    ("cu", "interstage"): "hot_copper",
    ("cu", "hot_supply"): "hot_copper",
    ("cu", "mixed_supply"): "hot_copper",
    ("cu", "fixture_mix"): "mixed_washbasin",
    ("cu", "return"): "return",
    ("cu", "heater_return"): "return",
    ("pex", "hot_supply"): "mixed_pex",
    ("pex", "mixed_supply"): "mixed_pex",
}
# Optional exceptions, keyed by case and then link ID. The distributed
# school example needs none. S7X inherits any S3 exceptions before applying
# its own. Review the resulting choices in resolved_links.csv.
ROLE_OVERRIDES = {}
DOMAIN_OVERRIDES = {}
VELOCITY_OVERRIDES_M_S = {}

# ==========================================================================
# Thermal, hydraulic and reporting options
# ==========================================================================

# Both plan axes use this scale. Elevations and physical pipe lengths are in metres.
MAP_UNITS_PER_METRE = 100
AXIAL_CONVECTION_FACTOR = 0.00025
CHUNK_FRAMES = 120

# These values describe the common five-day indicator calculation.
INDICATORS = {
    "enabled": True,
    # Fixed locations use the wetted surface. Moving histories follow the water.
    "fixed_location_temperature": "inner_surface",
    # Record area-weighted contact durations in 0.05 °C intervals for later comparisons.
    "surface_bins_per_C": 20,
    "wall_cardinal_C": [9.7, 38.5, 48.3],
    "bulk_cardinal_C": [9.7, 38.5, 48.3],
    "inactivation": {
        "temperature_C": [50.0, 55.0, 60.0, 70.0],
        "log10_per_s": [
            8.080808080808081e-05,
            0.0013333333333333333,
            0.013333333333333334,
            0.1092896174863388,
        ],
        "above_range": "cap",
        "source": "Cervero-Arago et al. 2015, "
        "doi:10.1371/journal.pone.0134726; conservative envelope of "
        "reported 4-log times",
    },
    # Fixed-location screen for the hot-water distribution maximum.
    "hot_tlrp_limit_log10_per_day": 4.0,
    "record_pipe_history": False,
    "include_heaters_in_length": False,
    "cold_source_reference_C": 6.0,
}


def indicator_options(domains, reset_outlets, folder):
    """Identify the distribution reference at the outlet of the last heater."""
    return dict(
        INDICATORS,
        domains=domains,
        reset_outlets=reset_outlets,
        output_dir=str(folder / "indicators"),
    )


def thermal_options(case, lengths, descents):
    """Set the common plan scale and any grouped heat-trap sections."""
    from thapps.temperature import ThermalOptions

    return ThermalOptions(
        integration_method="implicit",
        separate_pipe_wall=True,
        merge_adjacent_packages=True,
        merge_temperature_tolerance_C=0.1,
        axial_convection_mode="richardson",
        orientation_map_units_per_metre=MAP_UNITS_PER_METRE,
        inclined_run_length_m_by_link=lengths,
        buoyancy_entry_zone_runs=descents,
        buoyancy_entry_zone_mode="volume" if descents else "exact",
        source_boundary_axial_conduction=False,
        implicit_step_control="equilibrium_scaled",
        max_temperature_change_K=0.1,
    )


def coupling_options(case, assessment, patterns):
    """Use the same controller for both workflows and retain the hydraulic scaling."""
    from thapps.coupled import CouplingOptions

    # A scheduled stop can occur in any edited case. The hydraulic stepper
    # still checks the physical network and the live requests before reuse.
    has_idle_period = assessment and bool((patterns == 0).all(axis=1).any())
    return CouplingOptions(
        zero_fcv_mode="closed",
        circulation_mode="demand_compensated",
        hydraulic_failure_recovery="cold_restart_once",
        hydraulic_isolated_reference="source_equilibrium",
        hydraulic_recovery_order="restart_first",
        tmv_temperature_mode="ordered_volume",
        tmv_demand_substeps=5,
        tmv_refinement_span_C=2.0,
        record_tmv_streams=False,
        tmv_stream_max_iterations=200,
        hydraulic_max_restarts_per_step=3,
        tmv_fcv_control="single_regulated",
        hydraulic_length_scale=1.0 if case == "S0" else 2.0,
        # The same guarded zero-draw reference is available in both workflows.
        # Each solve rechecks it against the current pump and inlet commands.
        hydraulic_reuse_circulation_reference=True,
        stationary_zero_flow=has_idle_period,
    )


# ==========================================================================
# Technical data for the school pipes and insulation
# ==========================================================================

# Dimensions are in mm. THAPPS uses the internal
# diameter in the INP and the pipe wall thickness in each workbook.
# Keys are outside diameters. Values are the selected product wall thicknesses.
WALL_MM = {
    "cu": {
        10: 0.8,
        12: 1,
        15: 1,
        18: 1,
        22: 1,
        28: 1.2,
        35: 1.5,
        42: 1.5,
        54: 1.5,
        64: 2,
        76.1: 2,
        88.9: 2,
        108: 2.5,
    },
    "pex": {
        15: 2.5,
        16: 2.2,
        18: 2.5,
        20: 2.8,
        22: 3,
        25: 3.5,
        28: 4,
        32: 4.4,
        40: 5.5,
        50: 6.9,
        63: 8.6,
    },
}
FOAM_MINIMUM_MM = {10: 6, 12: 6, 15: 6, 18: 6, 22: 6, 28: 6, 35: 6, 42: 9, 54: 9, 64: 9, 76.1: 9}
WOOL_MINIMUM_MM = 20
