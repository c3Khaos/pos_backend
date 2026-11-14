import logging
from datetime import datetime, timezone, timedelta, time

from flask import request
from flask_restful import Resource
from flask_jwt_extended import jwt_required
from sqlalchemy import func, case, and_
from sqlalchemy.exc import IntegrityError

from models import CashReconciliation, Sale
from extensions import db
from utils.tenant import get_tenant_id, current_user_and_tenant, is_admin

log = logging.getLogger(__name__)

# Sales are stored as naive UTC; the shop runs on Nairobi time (UTC+3, no DST).
EAT = timedelta(hours=3)


def _today_eat():
    return (datetime.now(timezone.utc) + EAT).date()


def _parse_date(raw):
    """Returns (date, error). Defaults to today (EAT); rejects future dates."""
    if not raw:
        return _today_eat(), None
    try:
        d = datetime.strptime(raw, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None, "Invalid date format. Use YYYY-MM-DD"
    if d > _today_eat():
        return None, "Cannot reconcile a future date."
    return d, None


def _day_bounds_utc(target_date):
    """[start, end) in naive UTC for one EAT calendar day. A range filter (not
    cast(sale_date, Date)) fixes the 00:00-03:00 EAT bug and keeps any index on
    sale_date usable."""
    start = datetime.combine(target_date, time.min) - EAT
    return start, start + timedelta(days=1)


def _calculate_expected_for_date(target_date, tenant_id):
    """Expected cash-drawer and till totals for an EAT day, scoped to tenant."""
    start, end = _day_bounds_utc(target_date)
    paid = Sale.payment_status == "paid"

    def total(cond, col):
        return func.coalesce(func.sum(case((cond, col), else_=0)), 0)

    row = db.session.query(
        total(and_(paid, Sale.payment_method == "cash"),  Sale.total_amount),
        total(and_(paid, Sale.payment_method == "split"), func.coalesce(Sale.cash_amount, 0)),
        total(and_(paid, Sale.payment_method == "mpesa"), Sale.total_amount),
        total(and_(paid, Sale.payment_method == "split"), func.coalesce(Sale.mpesa_amount, 0)),
        total(paid, Sale.total_amount),
        total(Sale.payment_method == "credit", Sale.total_amount),
    ).filter(
        Sale.tenant_id == tenant_id,
        Sale.sale_date >= start,
        Sale.sale_date < end,
    ).one()

    cash, split_cash, mpesa, split_mpesa, total_sales, credit = (float(x or 0) for x in row)
    # TODO: expected cash still ignores cash refunds, cash advances, debtor cash
    # payments and cash expenses. Until those are subtracted, "difference" is
    # only meaningful on days with none of them.
    return {
        "expected_cash": round(cash + split_cash, 2),
        "expected_till": round(mpesa + split_mpesa, 2),
        "total_sales":   round(total_sales, 2),
        "credit_sales":  round(credit, 2),
    }


class ReconciliationResource(Resource):

    @jwt_required()
    def get(self):
        tenant_id = get_tenant_id()
        if not is_admin():
            return {"message": "Admin access required."}, 403

        target_date, err = _parse_date(request.args.get("date"))
        if err:
            return {"message": err}, 400

        expected = _calculate_expected_for_date(target_date, tenant_id)

        existing = CashReconciliation.query.filter_by(
            tenant_id=tenant_id, reconciled_date=target_date
        ).first()

        past = (CashReconciliation.query
                .filter_by(tenant_id=tenant_id)
                .order_by(CashReconciliation.reconciled_date.desc())
                .limit(30).all())

        return {
            "date":          target_date.isoformat(),
            "expected_cash": expected["expected_cash"],
            "expected_till": expected["expected_till"],
            "total_sales":   expected["total_sales"],
            "credit_sales":  expected["credit_sales"],
            "already_done":  existing.to_dict() if existing else None,
            "history":       [r.to_dict() for r in past],
        }, 200

    @jwt_required()
    def post(self):
        user, tenant_id = current_user_and_tenant()
        if not user or user.role != "admin":
            return {"message": "Admin access required."}, 403

        data = request.get_json(silent=True) or {}
        notes = str(data.get("notes") or "").strip()[:500]

        target_date, err = _parse_date(data.get("date"))
        if err:
            return {"message": err}, 400

        if data.get("actual_cash") in (None, ""):
            return {"message": "Actual cash count is required."}, 400
        try:
            actual_cash = float(data["actual_cash"])
            raw_till = data.get("actual_till")
            actual_till = float(raw_till) if raw_till not in (None, "") else None
        except (TypeError, ValueError):
            return {"message": "Invalid amount."}, 400
        if actual_cash < 0 or (actual_till is not None and actual_till < 0):
            return {"message": "Amounts cannot be negative."}, 400

        existing = CashReconciliation.query.filter_by(
            tenant_id=tenant_id, reconciled_date=target_date
        ).first()
        if existing:
            return {
                "message":  f"Already reconciled for {target_date}.",
                "existing": existing.to_dict(),
            }, 409

        expected = _calculate_expected_for_date(target_date, tenant_id)

        # A blank till must not silently become 0 when M-Pesa money was expected.
        if actual_till is None:
            if expected["expected_till"] > 0:
                return {"message": "Till total is required: M-Pesa sales were recorded for this day."}, 400
            actual_till = 0.0

        cash_difference = round(actual_cash - expected["expected_cash"], 2)
        till_difference = round(actual_till - expected["expected_till"], 2)

        till_summary = (
            f"TILL: expected={expected['expected_till']:.2f}, "
            f"actual={actual_till:.2f}, diff={till_difference:.2f}"
        )
        full_notes = f"{till_summary} | {notes}" if notes else till_summary

        try:
            recon = CashReconciliation(
                tenant_id       = tenant_id,
                reconciled_date = target_date,
                expected_cash   = expected["expected_cash"],
                actual_cash     = actual_cash,
                difference      = cash_difference,
                notes           = full_notes,
                reconciled_by   = user.id,
            )
            db.session.add(recon)
            db.session.commit()
        except IntegrityError:
            # Two admins / a double-click raced past the check above. Only
            # truly blocked once a UNIQUE (tenant_id, reconciled_date) exists.
            db.session.rollback()
            return {"message": f"Already reconciled for {target_date}."}, 409
        except Exception:
            db.session.rollback()
            log.exception("Reconciliation save failed (tenant %s, %s)", tenant_id, target_date)
            return {"message": "Could not save reconciliation. Please try again."}, 500

        return {
            **recon.to_dict(),
            "expected_till":   expected["expected_till"],
            "actual_till":     actual_till,
            "till_difference": till_difference,
            "total_sales":     expected["total_sales"],
            "credit_sales":    expected["credit_sales"],
        }, 201