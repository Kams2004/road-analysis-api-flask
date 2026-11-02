"""Validated tab of the validation page: GET /detections/queue?status=validated,corrected&sort=-reviewed_at&reviewer=…"""
import inspect

from sqlalchemy import select


def _filters(**over):
    from app.modules.m06_hazards.routes.detections import DetectionFilters
    args = {n: p.default.default if hasattr(p.default, "default") else p.default
            for n, p in inspect.signature(DetectionFilters.__init__).parameters.items() if n != "self"}
    return DetectionFilters(**{**args, **over})


def test_reviewer_filter_and_decision_time_sort():
    from app.modules.m06_hazards.models.detection import Detection
    from app.modules.m06_hazards.routes.detections import SORTS, _order
    f = _filters(reviewer=" ana ", sort="-reviewed_at")
    sql = str(_order(f.apply(select(Detection)), f.sort, SORTS, Detection.id)
              .compile(compile_kwargs={"literal_binds": True})).lower()
    assert "reviewed_by) like lower('%ana%')" in sql or "reviewed_by ilike '%ana%'" in sql
    assert "coalesce(detections.reviewed_at, detections.created_at) desc" in sql


def test_queue_documents_the_new_options():
    from app.main import app
    app.openapi_schema = None
    params = {p["name"]: p for p in app.openapi()["paths"]["/detections/queue"]["get"]["parameters"]}
    assert "reviewer" in params and "reviewed_at" in params["sort"]["description"]


async def test_decisions_lock_the_detection_row():
    """Two validators deciding the same detection at once: the row lock serialises them (Postgres FOR UPDATE)."""
    from app.modules.m06_hazards.routes.detections import _get
    calls = []

    class FakeDb:
        async def get(self, model, ident, **kw):
            calls.append(kw)
            return object()

    await _get(FakeDb(), "x", lock=True)
    await _get(FakeDb(), "x")
    assert calls[0] == {"with_for_update": True, "populate_existing": True}
    assert calls[1] == {"with_for_update": None, "populate_existing": False}
