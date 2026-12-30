"""Register the fork's local route modules on demand.

Keeping the heavy imports inside the registration function lets the desktop
host build this group on its worker thread instead of during ``api_server``
import.
"""

from __future__ import annotations

from fastapi import FastAPI


def register_local_routes(app: FastAPI) -> None:
    from src.api.chart_market_routes import register_market_routes as register_chart_market_routes

    register_chart_market_routes(app)
    from src.api.udf_routes import register_udf_routes

    register_udf_routes(app)
    from src.api.alerts_routes import register_alerts_routes

    register_alerts_routes(app)
    from src.api.warehouse_routes import register_warehouse_routes

    register_warehouse_routes(app)
