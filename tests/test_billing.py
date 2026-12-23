from decimal import Decimal
import pytest

from app.core.exceptions import BillingError
from app.services.billing_service import compute_session_bilateral_billing


def test_part_time_one_on_one():
    res = compute_session_bilateral_billing(
        class_mode="one_on_one",
        teacher_tier="part_time",
        payout_strategy_name="headcount_tiered",
        payout_config={"one_on_one": 200},
        attended_count=1,
    )
    assert res.teacher_payout == Decimal("200.00")
    assert res.student_unit_fee == Decimal("250.00")
    assert res.gross_margin == Decimal("50.00")


def test_part_time_small_class_tiered():
    cfg = {
        "small_class_base": 250,
        "tiers": [
            {"min": 1, "max": 4, "amount": 250},
            {"min": 5, "max": 8, "amount": 300},
        ],
    }
    res_small = compute_session_bilateral_billing("small_class", "part_time", "headcount_tiered", cfg, 4)
    assert res_small.teacher_payout == Decimal("250.00")
    assert res_small.student_unit_fee == Decimal("150.00")
    assert res_small.total_student_revenue == Decimal("600.00")

    res_large = compute_session_bilateral_billing("small_class", "part_time", "headcount_tiered", cfg, 6)
    assert res_large.teacher_payout == Decimal("300.00")
    assert res_large.total_student_revenue == Decimal("900.00")


def test_pro_teacher_one_on_one():
    res = compute_session_bilateral_billing(
        class_mode="one_on_one",
        teacher_tier="pro",
        payout_strategy_name="fixed_per_session",
        payout_config={"fixed": 1000},
        attended_count=1,
    )
    assert res.teacher_payout == Decimal("1000.00")
    assert res.student_unit_fee == Decimal("1000.00")


def test_pro_teacher_small_class_dynamic_split_precision():
    """核心财务测试：专业老师 1000 元固定课酬，实到 3 人时按 Decimal 精确均摊为 333.33"""
    res = compute_session_bilateral_billing(
        class_mode="small_class",
        teacher_tier="pro",
        payout_strategy_name="fixed_per_session",
        payout_config={"fixed": 1000},
        attended_count=3,
    )
    assert res.teacher_payout == Decimal("1000.00")
    assert res.student_unit_fee == Decimal("333.33")
    assert isinstance(res.student_unit_fee, Decimal)


def test_zero_attendance_guards_against_division_by_zero():
    """全员请假时防止除零异常，双方记 0 元"""
    res = compute_session_bilateral_billing(
        class_mode="small_class",
        teacher_tier="pro",
        payout_strategy_name="fixed_per_session",
        payout_config={"fixed": 1500},
        attended_count=0,
    )
    assert res.teacher_payout == Decimal("0.00")
    assert res.student_unit_fee == Decimal("0.00")


def test_negative_attendance_raises():
    with pytest.raises(BillingError):
        compute_session_bilateral_billing("small_class", "pro", "fixed_per_session", {"fixed": 1200}, -1)
