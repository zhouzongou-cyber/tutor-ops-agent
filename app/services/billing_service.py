from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.exceptions import BillingError, ResourceNotFoundError
from app.models.domain import (
    ClassSession,
    SessionRecord,
    SettlementBill,
    Student,
    Teacher,
    TeacherPayout,
)

BILLABLE_ATTENDANCE_STATUSES = {"present", "late", "early_leave"}


def quantize_money(amount: Decimal) -> Decimal:
    """财务金额统一保留两位小数，使用四舍五入(ROUND_HALF_UP)，严禁使用 float"""
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class TeacherPayoutStrategy(ABC):
    @abstractmethod
    def calculate(self, class_mode: str, attended_count: int, config: dict) -> Decimal:
        ...


class FixedPerSessionStrategy(TeacherPayoutStrategy):
    """专业初中老师：按科目固定每节课酬（如 1000-1500 元/节）"""

    def calculate(self, class_mode: str, attended_count: int, config: dict) -> Decimal:
        if attended_count <= 0:
            return Decimal("0.00")
        fixed = Decimal(str(config.get("fixed", 1200)))
        return quantize_money(fixed)


class HeadcountTieredStrategy(TeacherPayoutStrategy):
    """
    兼职大学生老师：
    - 一对一默认 200 元/节
    - 小班默认 250 元/节，支持按实到人数阶梯浮动（人数多高一点、人少低一点）
    """

    def calculate(self, class_mode: str, attended_count: int, config: dict) -> Decimal:
        if attended_count <= 0:
            return Decimal("0.00")
        if class_mode == "one_on_one":
            return quantize_money(Decimal(str(config.get("one_on_one", 200))))

        tiers = config.get("tiers")
        if tiers:
            for tier in tiers:
                if tier["min"] <= attended_count <= tier["max"]:
                    return quantize_money(Decimal(str(tier["amount"])))
        base = Decimal(str(config.get("small_class_base", 250)))
        return quantize_money(base)


PAYOUT_STRATEGIES: dict[str, TeacherPayoutStrategy] = {
    "fixed_per_session": FixedPerSessionStrategy(),
    "headcount_tiered": HeadcountTieredStrategy(),
}


@dataclass(frozen=True)
class SessionBillingResult:
    attended_count: int
    teacher_payout: Decimal
    student_unit_fee: Decimal
    total_student_revenue: Decimal
    gross_margin: Decimal
    rounding_variance: Decimal = Decimal("0.00")


def compute_session_bilateral_billing(
    class_mode: str,
    teacher_tier: str,
    payout_strategy_name: str,
    payout_config: dict,
    attended_count: int,
) -> SessionBillingResult:
    """
    根据真实教培规则计算单节课双边费用：
    - 兼职大学生 × 一对一：老师约 200，学生收 250
    - 兼职大学生 × 小班：老师约 250（支持人数阶梯），学生 150/人
    - 专业老师 × 一对一：老师固定课酬，学生收 1000
    - 专业老师 × 小班：老师固定课酬(1000-1500)，学生按 老师课酬 ÷ 实到人数 均摊；
      除不尽的 1 分钱尾差（如 1000 / 3 = 333.33，3 人共收 999.99，少 0.01）显式记入 rounding_variance 由机构承担，
      满足恒等式：total_student_revenue + rounding_variance == teacher_payout。
    - 若实到人数 = 0（全员请假）：双方费用均为 0，防止除零异常
    """
    if attended_count < 0:
        raise BillingError("实到人数不能为负数")
    if attended_count == 0:
        return SessionBillingResult(
            attended_count=0,
            teacher_payout=Decimal("0.00"),
            student_unit_fee=Decimal("0.00"),
            total_student_revenue=Decimal("0.00"),
            gross_margin=Decimal("0.00"),
            rounding_variance=Decimal("0.00"),
        )

    strategy = PAYOUT_STRATEGIES.get(payout_strategy_name)
    if not strategy:
        raise BillingError(f"不支持的课酬策略: {payout_strategy_name}")

    teacher_payout = strategy.calculate(class_mode, attended_count, payout_config)
    is_pro_split = False

    if class_mode == "one_on_one":
        student_unit_fee = Decimal("250.00") if teacher_tier == "part_time" else Decimal("1000.00")
    elif class_mode == "small_class":
        if teacher_tier == "part_time":
            student_unit_fee = Decimal("150.00")
        else:
            student_unit_fee = quantize_money(teacher_payout / Decimal(attended_count))
            is_pro_split = True
    else:
        raise BillingError(f"未知班型: {class_mode}")

    total_revenue = quantize_money(student_unit_fee * Decimal(attended_count))
    gross_margin = quantize_money(total_revenue - teacher_payout)
    rounding_variance = (
        quantize_money(teacher_payout - total_revenue) if is_pro_split else Decimal("0.00")
    )
    return SessionBillingResult(
        attended_count=attended_count,
        teacher_payout=teacher_payout,
        student_unit_fee=student_unit_fee,
        total_student_revenue=total_revenue,
        gross_margin=gross_margin,
        rounding_variance=rounding_variance,
    )


def generate_student_settlement_bill(
    db: Session,
    student_id: int,
    period_start: date,
    period_end: date,
) -> SettlementBill:
    """事务化生成学生周期结算单（SELECT ... FOR UPDATE 行锁 + bill_id IS NULL 防重复结算）"""
    student = db.get(Student, student_id)
    if not student:
        raise ResourceNotFoundError(f"学生 ID={student_id} 不存在")

    tz = settings.tz
    start_dt = datetime.combine(period_start, time(0, 0), tzinfo=tz)
    end_dt = datetime.combine(period_end + timedelta(days=1), time(0, 0), tzinfo=tz)

    stmt = (
        select(SessionRecord)
        .join(ClassSession, SessionRecord.session_id == ClassSession.id)
        .where(
            and_(
                SessionRecord.student_id == student_id,
                SessionRecord.bill_id.is_(None),
                ClassSession.status == "completed",
                ClassSession.start_time >= start_dt,
                ClassSession.start_time < end_dt,
            )
        )
        .with_for_update()
    )
    records = list(db.scalars(stmt).all())
    if not records:
        raise BillingError(
            f"学生 {student.name} 在 {period_start} 至 {period_end} 期间没有未结算的已完成课次"
        )

    attended_count = sum(1 for r in records if r.attendance_status in BILLABLE_ATTENDANCE_STATUSES)
    leave_count = sum(1 for r in records if r.attendance_status == "leave")
    total_amount = quantize_money(sum((r.billable_amount for r in records), Decimal("0.00")))

    bill = SettlementBill(
        student_id=student_id,
        period_start=period_start,
        period_end=period_end,
        attended_count=attended_count,
        leave_count=leave_count,
        total_amount=total_amount,
        status="unpaid",
    )
    db.add(bill)
    db.flush()

    for r in records:
        r.bill_id = bill.id

    db.commit()
    db.refresh(bill)
    return bill


def mark_student_bill_paid(db: Session, bill_id: int) -> SettlementBill:
    """标记学生结算单已收款"""
    bill = db.scalar(
        select(SettlementBill).where(SettlementBill.id == bill_id).with_for_update()
    )
    if not bill:
        raise ResourceNotFoundError(f"学生账单 ID={bill_id} 不存在")
    if bill.status == "void":
        raise BillingError(f"学生账单 ID={bill_id} 已红冲作废，无法标记收款")
    if bill.status == "paid":
        raise BillingError(f"学生账单 ID={bill_id} 已处于已收款状态，请勿重复操作")

    bill.status = "paid"
    db.commit()
    db.refresh(bill)
    return bill


def void_student_settlement_bill(db: Session, bill_id: int) -> dict:
    """
    红冲作废学生结算单：
    将账单状态置为 void，并原子释放关联的所有 session_records.bill_id = NULL，允许修正考勤后重新出账。
    """
    bill = db.scalar(
        select(SettlementBill).where(SettlementBill.id == bill_id).with_for_update()
    )
    if not bill:
        raise ResourceNotFoundError(f"学生账单 ID={bill_id} 不存在")
    if bill.status == "void":
        raise BillingError(f"学生账单 ID={bill_id} 已红冲作废，请勿重复操作")

    records = list(
        db.scalars(
            select(SessionRecord).where(SessionRecord.bill_id == bill_id).with_for_update()
        ).all()
    )
    for rec in records:
        rec.bill_id = None

    bill.status = "void"
    db.commit()
    return {
        "bill_id": bill.id,
        "student_id": bill.student_id,
        "status": "void",
        "released_record_count": len(records),
    }


def generate_teacher_payout(
    db: Session,
    teacher_id: int,
    period_start: date,
    period_end: date,
) -> TeacherPayout:
    """为指定老师生成防重复课酬结算单"""
    teacher = db.get(Teacher, teacher_id)
    if not teacher:
        raise ResourceNotFoundError(f"老师 ID={teacher_id} 不存在")

    tz = settings.tz
    start_dt = datetime.combine(period_start, time(0, 0), tzinfo=tz)
    end_dt = datetime.combine(period_end + timedelta(days=1), time(0, 0), tzinfo=tz)

    stmt = (
        select(ClassSession)
        .where(
            and_(
                ClassSession.teacher_id == teacher_id,
                ClassSession.payout_id.is_(None),
                ClassSession.status == "completed",
                ClassSession.start_time >= start_dt,
                ClassSession.start_time < end_dt,
            )
        )
        .with_for_update()
    )
    sessions = list(db.scalars(stmt).all())
    if not sessions:
        raise BillingError(
            f"老师 {teacher.name} 在 {period_start} 至 {period_end} 期间没有未结算的已完成课次"
        )

    total_payout = quantize_money(
        sum((s.teacher_payout_snapshot for s in sessions), Decimal("0.00"))
    )
    payout = TeacherPayout(
        teacher_id=teacher_id,
        period_start=period_start,
        period_end=period_end,
        session_count=len(sessions),
        total_payout=total_payout,
        status="unpaid",
    )
    db.add(payout)
    db.flush()

    for s in sessions:
        s.payout_id = payout.id

    db.commit()
    db.refresh(payout)
    return payout


def mark_teacher_payout_paid(db: Session, payout_id: int) -> TeacherPayout:
    """标记老师课酬结算单已发放"""
    payout = db.scalar(
        select(TeacherPayout).where(TeacherPayout.id == payout_id).with_for_update()
    )
    if not payout:
        raise ResourceNotFoundError(f"老师课酬单 ID={payout_id} 不存在")
    if payout.status == "void":
        raise BillingError(f"老师课酬单 ID={payout_id} 已红冲作废，无法标记发放")
    if payout.status == "paid":
        raise BillingError(f"老师课酬单 ID={payout_id} 已处于已发放状态，请勿重复操作")

    payout.status = "paid"
    db.commit()
    db.refresh(payout)
    return payout


def void_teacher_payout(db: Session, payout_id: int) -> dict:
    """
    红冲作废老师课酬单：
    将课酬单状态置为 void，并原子释放关联的所有 class_sessions.payout_id = NULL，允许修正考勤后重新核算。
    """
    payout = db.scalar(
        select(TeacherPayout).where(TeacherPayout.id == payout_id).with_for_update()
    )
    if not payout:
        raise ResourceNotFoundError(f"老师课酬单 ID={payout_id} 不存在")
    if payout.status == "void":
        raise BillingError(f"老师课酬单 ID={payout_id} 已红冲作废，请勿重复操作")

    sessions = list(
        db.scalars(
            select(ClassSession).where(ClassSession.payout_id == payout_id).with_for_update()
        ).all()
    )
    for s in sessions:
        s.payout_id = None

    payout.status = "void"
    db.commit()
    return {
        "payout_id": payout.id,
        "teacher_id": payout.teacher_id,
        "status": "void",
        "released_session_count": len(sessions),
    }


def list_student_bills(
    db: Session,
    student_id: int | None = None,
    status: str | None = None,
) -> list[dict]:
    stmt = select(SettlementBill).order_by(SettlementBill.id.desc())
    if student_id is not None:
        stmt = stmt.where(SettlementBill.student_id == student_id)
    if status and status != "all":
        stmt = stmt.where(SettlementBill.status == status)
    bills = db.scalars(stmt).all()
    return [
        {
            "bill_id": b.id,
            "student_id": b.student_id,
            "student_name": b.student.name if b.student else "",
            "period_start": str(b.period_start),
            "period_end": str(b.period_end),
            "attended_count": b.attended_count,
            "leave_count": b.leave_count,
            "total_amount": str(b.total_amount),
            "status": b.status,
            "created_at": b.created_at.isoformat() if b.created_at else None,
        }
        for b in bills
    ]


def list_teacher_payouts(
    db: Session,
    teacher_id: int | None = None,
    status: str | None = None,
) -> list[dict]:
    stmt = select(TeacherPayout).order_by(TeacherPayout.id.desc())
    if teacher_id is not None:
        stmt = stmt.where(TeacherPayout.teacher_id == teacher_id)
    if status and status != "all":
        stmt = stmt.where(TeacherPayout.status == status)
    payouts = db.scalars(stmt).all()
    return [
        {
            "payout_id": p.id,
            "teacher_id": p.teacher_id,
            "teacher_name": p.teacher.name if p.teacher else "",
            "period_start": str(p.period_start),
            "period_end": str(p.period_end),
            "session_count": p.session_count,
            "total_payout": str(p.total_payout),
            "status": p.status,
            "created_at": p.created_at.isoformat() if p.created_at else None,
        }
        for p in payouts
    ]


def list_all_pending_catchups(db: Session, student_id: int | None = None) -> list[dict]:
    """查询全机构（或指定学生）所有挂起待补进度的缺课记录"""
    tz = settings.tz
    stmt = (
        select(SessionRecord)
        .join(ClassSession, SessionRecord.session_id == ClassSession.id)
        .where(SessionRecord.catchup_status == "pending")
        .order_by(ClassSession.start_time.desc())
    )
    if student_id is not None:
        stmt = stmt.where(SessionRecord.student_id == student_id)
    rows = db.scalars(stmt).all()
    return [
        {
            "record_id": r.id,
            "session_id": r.session_id,
            "student_id": r.student_id,
            "student_name": r.student.name,
            "grade_level": r.student.grade_level,
            "subject": r.session.subject,
            "teacher_name": r.session.teacher.name,
            "missed_date": r.session.start_time.astimezone(tz).strftime("%Y-%m-%d %H:%M"),
            "missed_topic": r.missed_topic,
            "catchup_status": r.catchup_status,
        }
        for r in rows
    ]


def get_student_billing_preview(
    db: Session,
    student_id: int,
    period_start: date,
    period_end: date,
) -> dict:
    """只读对账明细：供 Agent 生成微信发给家长的对账文本"""
    student = db.get(Student, student_id)
    if not student:
        raise ResourceNotFoundError(f"学生 ID={student_id} 不存在")

    tz = settings.tz
    start_dt = datetime.combine(period_start, time(0, 0), tzinfo=tz)
    end_dt = datetime.combine(period_end + timedelta(days=1), time(0, 0), tzinfo=tz)

    stmt = (
        select(SessionRecord)
        .join(ClassSession, SessionRecord.session_id == ClassSession.id)
        .where(
            and_(
                SessionRecord.student_id == student_id,
                ClassSession.start_time >= start_dt,
                ClassSession.start_time < end_dt,
            )
        )
        .order_by(ClassSession.start_time)
    )
    records = list(db.scalars(stmt).all())
    items = []
    total = Decimal("0.00")
    unbilled_total = Decimal("0.00")
    pending_catchups = []

    for r in records:
        s = r.session
        total += r.billable_amount
        if r.bill_id is None and s.status == "completed":
            unbilled_total += r.billable_amount
        if r.catchup_status == "pending":
            pending_catchups.append(
                {
                    "record_id": r.id,
                    "subject": s.subject,
                    "date": s.start_time.astimezone(tz).strftime("%Y-%m-%d"),
                    "missed_topic": r.missed_topic,
                }
            )
        items.append(
            {
                "session_id": s.id,
                "date": s.start_time.astimezone(tz).strftime("%Y-%m-%d %H:%M"),
                "subject": s.subject,
                "teacher": s.teacher.name,
                "class_mode": s.class_mode,
                "enrollment_type": r.enrollment_type,
                "attendance_status": r.attendance_status,
                "billable_amount": str(r.billable_amount),
                "billed": r.bill_id is not None,
                "bill_id": r.bill_id,
            }
        )

    return {
        "student_id": student.id,
        "student_name": student.name,
        "grade_level": student.grade_level,
        "period": f"{period_start} ~ {period_end}",
        "total_amount": str(quantize_money(total)),
        "unbilled_amount": str(quantize_money(unbilled_total)),
        "records": items,
        "pending_catchups": pending_catchups,
    }
