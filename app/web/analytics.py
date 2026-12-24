"""Веб-страница аналитики и выгрузка отчётов CSV/XLSX."""

from __future__ import annotations

from datetime import UTC, datetime
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.models import Category, Company, Department, Employee
from app.models.enums import Channel
from app.services.analytics import (
    AnalyticsFilters,
    compute_metrics,
    export_csv,
    export_xlsx,
    parse_filters,
)
from app.web.utils import render, require_roles

analytics_router = APIRouter(include_in_schema=False)

ANALYTICS_ROLES = ("admin", "manager", "tracker")


def _build_filters(
    *,
    date_from: str | None,
    date_to: str | None,
    company_id: str | None,
    channel: str | None,
    department_id: str | None,
    category_id: str | None,
    employee_id: str | None,
) -> AnalyticsFilters:
    return parse_filters(
        date_from=date_from,
        date_to=date_to,
        company_id=company_id,
        channel=channel,
        department_id=department_id,
        category_id=category_id,
        employee_id=employee_id,
    )


def _export_query(filters: AnalyticsFilters) -> str:
    params: dict[str, str] = {}
    for key, value in filters.to_dict().items():
        if value is not None and value != "":
            params[key] = str(value)
    return urlencode(params)


@analytics_router.get("/analytics", response_class=HTMLResponse)
def analytics_page(
    request: Request,
    date_from: str | None = None,
    date_to: str | None = None,
    company_id: str | None = None,
    channel: str | None = None,
    department_id: str | None = None,
    category_id: str | None = None,
    employee_id: str | None = None,
    user: dict = Depends(require_roles(*ANALYTICS_ROLES)),
    db: Session = Depends(get_db),
):
    filters = _build_filters(
        date_from=date_from,
        date_to=date_to,
        company_id=company_id,
        channel=channel,
        department_id=department_id,
        category_id=category_id,
        employee_id=employee_id,
    )
    metrics = compute_metrics(db, filters)
    companies = list(db.scalars(select(Company).order_by(Company.name)).all())
    departments = list(db.scalars(select(Department).order_by(Department.name)).all())
    categories = list(
        db.scalars(select(Category).order_by(Category.sort_order, Category.name)).all()
    )
    employees = list(db.scalars(select(Employee).order_by(Employee.full_name)).all())
    filter_values = {key: (value or "") for key, value in filters.to_dict().items()}
    return render(
        request,
        "analytics.html",
        {
            "user": user,
            "metrics": metrics,
            "filters": filters,
            "filter_values": filter_values,
            "export_query": _export_query(filters),
            "companies": companies,
            "departments": departments,
            "categories": categories,
            "employees": employees,
            "channels": [channel_item.value for channel_item in Channel],
        },
    )


@analytics_router.get("/analytics/export")
def analytics_export(
    format: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    company_id: str | None = None,
    channel: str | None = None,
    department_id: str | None = None,
    category_id: str | None = None,
    employee_id: str | None = None,
    user: dict = Depends(require_roles(*ANALYTICS_ROLES)),
    db: Session = Depends(get_db),
):
    export_format = (format or "").strip().lower()
    if export_format not in {"csv", "xlsx"}:
        return JSONResponse(
            status_code=400,
            content={
                "error": {
                    "code": "invalid_format",
                    "message": "Допустимый формат выгрузки: csv или xlsx",
                }
            },
        )
    filters = _build_filters(
        date_from=date_from,
        date_to=date_to,
        company_id=company_id,
        channel=channel,
        department_id=department_id,
        category_id=category_id,
        employee_id=employee_id,
    )
    metrics = compute_metrics(db, filters)
    timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    if export_format == "csv":
        content = export_csv(metrics, filters)
        media_type = "text/csv; charset=utf-8"
    else:
        content = export_xlsx(metrics, filters)
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    filename = f"analytics_{timestamp}.{export_format}"
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
