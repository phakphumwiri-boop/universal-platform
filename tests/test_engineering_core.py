import math

import pytest

from universal_platform.engineering.assembly import (
    Assembly,
    Joint,
    JointType,
    PartOccurrence,
)
from universal_platform.engineering.constraints import (
    Constraint,
    ConstraintKind,
    evaluate_constraints,
)
from universal_platform.engineering.errors import (
    DimensionMismatchError,
    EngineeringError,
    InvalidModelError,
    SolverError,
)
from universal_platform.engineering.geometry import Box, Cylinder, Vec3
from universal_platform.engineering.linear_solver import solve_linear
from universal_platform.engineering.provenance import (
    EvidenceKind,
    EvidenceRecord,
    EvidenceStatus,
)
from universal_platform.engineering.quantity import Quantity
from universal_platform.engineering.safety import RiskTier, SafetyDecision, SafetyGate
from universal_platform.engineering.simulation import solve_static_linear_system


def test_quantity_conversion_and_dimensions():
    assert Quantity.of(25, "mm").in_unit("m") == pytest.approx(0.025)
    assert (Quantity.of(2, "m") + Quantity.of(30, "cm")).in_unit("m") == pytest.approx(2.3)
    with pytest.raises(DimensionMismatchError):
        _ = Quantity.of(1, "m") + Quantity.of(1, "s")


def test_quantity_multiplication_combines_dimensions():
    area = Quantity.of(2, "m") * Quantity.of(3, "m")
    assert area.dimension == (2, 0, 0, 0, 0)
    assert area.si_value == 6


def test_linear_solver_with_pivoting():
    result = solve_linear([[0, 2], [1, 1]], [4, 3])
    assert result.solution == pytest.approx((1, 2))
    assert result.residual_inf < 1e-10


def test_linear_solver_rejects_singular():
    with pytest.raises(SolverError):
        solve_linear([[1, 2], [2, 4]], [1, 2])


def test_parametric_primitives_validate_and_measure():
    assert Box(2, 3, 4).volume == 24
    assert Cylinder(1, 2).volume == pytest.approx(2 * math.pi)
    with pytest.raises(InvalidModelError):
        Box(0, 1, 1)


def test_assembly_joint_contract():
    a = Assembly("a", (PartOccurrence("base", "p1", "r1"), PartOccurrence("arm", "p2", "r1")),
                 (Joint("j1", "base", "arm", JointType.REVOLUTE, Vec3(0, 0, 1), -1, 1),))
    assert a.validate() == ()
    assert a.nominal_joint_dof == 1


def test_constraint_results_are_explicit():
    c = Constraint("c1", "length", ConstraintKind.MAXIMUM, Quantity.of(100, "mm"))
    result = evaluate_constraints({"length": Quantity.of(80, "mm")}, [c])
    assert result[0].status == "PASS"
    assert evaluate_constraints({}, [c])[0].status == "UNKNOWN"


def test_unknown_evidence_cannot_pass():
    with pytest.raises(ValueError):
        EvidenceRecord(EvidenceKind.UNKNOWN, EvidenceStatus.PASS, "unknown")


@pytest.mark.parametrize(
    "factory",
    [
        lambda: SafetyDecision("yes", RiskTier.LOW_CONSEQUENCE, "ACCEPTED", ()),
        lambda: SafetyDecision(True, "LOW_CONSEQUENCE", "ACCEPTED", ()),
        lambda: SafetyGate().evaluate("offline_calculation", "LOW_CONSEQUENCE"),
        lambda: SafetyGate().evaluate(
            "offline_calculation", RiskTier.LOW_CONSEQUENCE, approved=1
        ),
    ],
)
def test_safety_contract_rejects_wrong_runtime_types(factory):
    with pytest.raises(TypeError):
        factory()


def test_safety_gate_denies_physical_actions():
    gate = SafetyGate()
    assert not gate.evaluate("motor_control", RiskTier.PHYSICAL_EXECUTION, approved=True).allowed
    assert gate.evaluate("offline_calculation", RiskTier.LOW_CONSEQUENCE).allowed


def test_high_consequence_requires_review_and_approval():
    gate = SafetyGate()
    assert not gate.evaluate("design_review", RiskTier.HIGH_CONSEQUENCE).allowed
    assert gate.evaluate("design_review", RiskTier.HIGH_CONSEQUENCE,
                         approved=True, qualified_review=True).allowed


def test_linear_simulation_emits_limitations_and_evidence():
    result, evidence = solve_static_linear_system([[2, 0], [0, 4]], [4, 8])
    assert result.values == pytest.approx((2, 2))
    assert result.status is EvidenceStatus.PASS
    assert evidence.kind is EvidenceKind.SIMULATION
    assert "not finite-element analysis" in result.limitations[0]


@pytest.mark.parametrize(
    "coordinates",
    [
        (True, 0, 0),
        ("1", 0, 0),
        (10**400, 0, 0),
        (float("nan"), 0, 0),
        (float("inf"), 0, 0),
    ],
)
def test_vector_rejects_non_numeric_nonfinite_and_unrepresentable_values(coordinates):
    with pytest.raises(InvalidModelError):
        Vec3(*coordinates)


@pytest.mark.parametrize(
    "factory",
    [
        lambda: Box(True, 1, 1),
        lambda: Box(10**400, 1, 1),
        lambda: Cylinder(False, 1),
        lambda: Cylinder(1, float("inf")),
    ],
)
def test_analytic_primitives_reject_invalid_numeric_dimensions(factory):
    with pytest.raises(InvalidModelError):
        factory()


def test_analytic_primitives_normalize_integer_inputs_to_finite_floats():
    vector = Vec3(1, 2, 3)
    box = Box(2, 3, 4)
    cylinder = Cylinder(1, 2)

    assert (vector.x, vector.y, vector.z) == (1.0, 2.0, 3.0)
    assert all(isinstance(value, float) for value in (box.length, box.width, box.height))
    assert all(isinstance(value, float) for value in (cylinder.radius, cylinder.height))


@pytest.mark.parametrize(
    "value",
    [True, "2", 10**400, float("nan"), float("inf"), float("-inf")],
)
def test_quantity_rejects_non_numeric_nonfinite_and_unrepresentable_values(value):
    with pytest.raises(EngineeringError):
        Quantity.of(value, "m")


@pytest.mark.parametrize("scalar", [True, "2", float("nan"), float("inf")])
def test_quantity_scalar_arithmetic_rejects_ambiguous_or_nonfinite_values(scalar):
    quantity = Quantity.of(2, "m")
    with pytest.raises(EngineeringError):
        quantity * scalar
    with pytest.raises(EngineeringError):
        quantity / scalar


def test_quantity_rejects_unrepresentable_direct_snapshot_value():
    with pytest.raises(EngineeringError):
        Quantity(10**400, (1, 0, 0, 0, 0), "m")


@pytest.mark.parametrize("bad_value", [True, "1", 10**400, float("nan"), float("inf")])
def test_linear_solver_rejects_malformed_matrix_and_rhs_values(bad_value):
    with pytest.raises(SolverError):
        solve_linear([[bad_value]], [1])
    with pytest.raises(SolverError):
        solve_linear([[1]], [bad_value])


@pytest.mark.parametrize("bad_tolerance", [True, "1e-12", 10**400, 0, -1, float("nan")])
def test_linear_solver_rejects_malformed_tolerance(bad_tolerance):
    with pytest.raises(SolverError):
        solve_linear([[1]], [1], tolerance=bad_tolerance)


def test_linear_solver_accepts_immutable_numeric_sequences():
    result = solve_linear(((2.0, 0.0), (0.0, 4.0)), (4.0, 8.0))
    assert result.solution == pytest.approx((2.0, 2.0))
    assert result.residual_inf == pytest.approx(0.0)


@pytest.mark.parametrize(
    "factory",
    [
        lambda: Constraint("", "length", ConstraintKind.MAXIMUM, Quantity.of(1, "m")),
        lambda: Constraint("c", "", ConstraintKind.MAXIMUM, Quantity.of(1, "m")),
        lambda: Constraint("c", "length", "MAXIMUM", Quantity.of(1, "m")),
        lambda: Constraint("c", "length", ConstraintKind.MAXIMUM, 1),
        lambda: Constraint("c", "length", ConstraintKind.MAXIMUM, Quantity.of(1, "m"), hard=1),
    ],
)
def test_constraint_rejects_malformed_contract_fields(factory):
    with pytest.raises(InvalidModelError):
        factory()


@pytest.mark.parametrize("tolerance", [True, "1e-9", -1, 10**400, float("nan")])
def test_constraint_evaluation_rejects_invalid_tolerance(tolerance):
    constraint = Constraint("c.length", "length", ConstraintKind.MAXIMUM, Quantity.of(1, "m"))
    with pytest.raises(InvalidModelError):
        evaluate_constraints({"length": Quantity.of(0.5, "m")}, [constraint], tolerance=tolerance)


def test_constraint_evaluation_rejects_invalid_values_and_duplicate_ids():
    constraint = Constraint("c.length", "length", ConstraintKind.MAXIMUM, Quantity.of(1, "m"))
    with pytest.raises(InvalidModelError):
        evaluate_constraints({"length": 1}, [constraint])
    with pytest.raises(InvalidModelError):
        evaluate_constraints({"length": Quantity.of(0.5, "m")}, [constraint, constraint])


def test_constraint_evaluation_preserves_unknown_and_dimension_fail_closed_results():
    maximum = Constraint("c.max", "length", ConstraintKind.MAXIMUM, Quantity.of(1, "m"))
    mass = Constraint("c.mass", "mass", ConstraintKind.MAXIMUM, Quantity.of(1, "kg"))
    results = evaluate_constraints({"mass": Quantity.of(0.5, "kg")}, [maximum, mass])

    assert [item.status for item in results] == ["UNKNOWN", "PASS"]


def test_quantity_rejects_non_quantity_addition_and_subtraction():
    quantity = Quantity.of(1, "m")
    with pytest.raises(EngineeringError):
        _ = quantity + 1
    with pytest.raises(EngineeringError):
        _ = quantity - "1"


@pytest.mark.parametrize(
    "assembly",
    [
        Assembly(None, (), ()),
        Assembly("assembly", [], ()),
        Assembly("assembly", (object(),), ()),
        Assembly("assembly", (PartOccurrence("base", "part", "1"),), [Joint("j", "base", "base", JointType.FIXED)]),
        Assembly("assembly", (PartOccurrence("base", "part", "1"),), (Joint("j", "base", "base", JointType.REVOLUTE, axis=object()),)),
        Assembly("assembly", (PartOccurrence("base", "part", "1"),), (Joint("j", "base", "base", JointType.FIXED, lower_limit=True),)),
    ],
)
def test_assembly_validation_reports_malformed_contracts_without_crashing(assembly):
    errors = assembly.validate()
    assert errors
    assert all(isinstance(item, str) and item for item in errors)


def test_assembly_validation_rejects_nonfinite_and_inverted_joint_limits():
    occurrences = (PartOccurrence("base", "part", "1"), PartOccurrence("arm", "part", "1"))
    nonfinite = Assembly(
        "assembly",
        occurrences,
        (Joint("joint.nonfinite", "base", "arm", JointType.REVOLUTE, Vec3(0, 0, 1), float("inf"), 2),),
    )
    inverted = Assembly(
        "assembly",
        occurrences,
        (Joint("joint.inverted", "base", "arm", JointType.REVOLUTE, Vec3(0, 0, 1), 3, 2),),
    )

    assert any("non-finite lower" in item for item in nonfinite.validate())
    assert any("inverted limits" in item for item in inverted.validate())


def test_assembly_validation_handles_extreme_finite_joint_axis_without_overflow():
    assembly = Assembly(
        "assembly",
        (PartOccurrence("base", "part", "1"), PartOccurrence("arm", "part", "1")),
        (Joint("joint.extreme", "base", "arm", JointType.REVOLUTE, Vec3(1e308, 0, 0)),),
    )
    assert any("normalized to unit length" in item for item in assembly.validate())


@pytest.mark.parametrize(
    "args",
    [
        (None, RiskTier.LOW_CONSEQUENCE, {}),
        ("", RiskTier.LOW_CONSEQUENCE, {}),
        ("offline", "LOW_CONSEQUENCE", {}),
        ("offline", RiskTier.LOW_CONSEQUENCE, {"approved": 1}),
        ("offline", RiskTier.LOW_CONSEQUENCE, {"qualified_review": "yes"}),
    ],
)
def test_safety_gate_rejects_malformed_decision_inputs(args):
    action, tier, kwargs = args
    with pytest.raises((TypeError, ValueError)):
        SafetyGate().evaluate(action, tier, **kwargs)


def test_safety_decision_rejects_inconsistent_or_physical_approval():
    from universal_platform.engineering.safety import SafetyDecision

    with pytest.raises(ValueError):
        SafetyDecision(True, RiskTier.LOW_CONSEQUENCE, "REJECTED", ())
    with pytest.raises(ValueError):
        SafetyDecision(True, RiskTier.PHYSICAL_EXECUTION, "ACCEPTED", ())
    with pytest.raises(ValueError):
        SafetyDecision(False, RiskTier.HIGH_CONSEQUENCE, "REJECTED", ())
