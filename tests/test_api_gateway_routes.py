import re
from pathlib import Path

from api import api_handler

API_GATEWAY_TF = Path(__file__).parent.parent / "terraform" / "api_gateway.tf"
PUBLIC_READ_TF = API_GATEWAY_TF.parent / "api_public_read.tf"  # the one route that has its own function


def _terraform_routes() -> set[str]:
    block = re.search(r"api_routes\s*=\s*\[(.*?)\]", API_GATEWAY_TF.read_text(encoding="utf-8"), re.DOTALL)
    assert block is not None, "api_routes list not found in api_gateway.tf"
    dedicated = re.findall(r'route_key\s*=\s*"((?:GET|POST|PUT|DELETE) [^"]+)"', PUBLIC_READ_TF.read_text(encoding="utf-8"))
    return set(re.findall(r'"((?:GET|POST|PUT|DELETE) [^"]+)"', block.group(1))) | set(dedicated)


# Handlers registered in api_handler with no API Gateway route. Nothing in the repo (docs, callers,
# tests, deploy probes) says whether they are meant to be public, so exposure is an open owner decision.
# The exact-set assertion below fails when this list goes stale in either direction. R7 (AWS Cost
# Recovery): GET /creators/{creatorId}/summary -- the one entry this set used to carry -- was removed
# entirely (handler and all), so this is empty rather than deleted: a future dead handler should still
# be caught here, not silently exempted.
_HANDLERS_WITHOUT_GATEWAY_ROUTE: set[str] = set()


def test_every_api_gateway_route_has_a_handler_or_a_deliberate_retired_answer():
    assert _terraform_routes() <= set(api_handler._ROUTES) | set(api_handler._RETIRED_ROUTES)


def test_on_this_day_is_published_as_the_public_get_only():
    """F37 is a read: one GET route, no writing method on its path."""
    assert {route for route in _terraform_routes() if "on-this-day" in route} == {"GET /creators/{creatorId}/videos/on-this-day"}


def test_the_cors_rule_is_unchanged_by_the_public_on_this_day_read():
    """A browser's cross-origin GET is already allowed by the existing rule: F37 changes nothing in it."""
    block = re.search(r"cors_configuration\s*\{(.*?)\}", API_GATEWAY_TF.read_text(encoding="utf-8"), re.DOTALL).group(1)
    allowed = {name: re.findall(r'"([^"]+)"', re.search(name + r"\s*=\s*\[(.*?)\]", block).group(1)) for name in ("allow_origins", "allow_methods", "allow_headers")}

    assert allowed == {"allow_origins": ["*"], "allow_methods": ["GET", "POST", "PUT", "DELETE"], "allow_headers": ["content-type", "x-admin-key", "x-client-secret"]}


def test_every_handler_route_has_a_gateway_route_except_the_ones_without_one():
    assert set(api_handler._ROUTES) - _terraform_routes() == _HANDLERS_WITHOUT_GATEWAY_ROUTE


def test_dashboard_routes_are_wired():
    routes = _terraform_routes()

    assert {"GET /dashboard/chart-catalog"} <= routes


def test_topics_route_is_wired():
    assert "GET /topics" in _terraform_routes()


def test_about_content_route_is_wired():
    assert "GET /about-content" in _terraform_routes()


# --- R7/R9 retired routes: kept at the gateway, answered with 410 by the Lambda -------------------------


def test_retired_routes_stay_at_the_gateway_so_clients_get_a_lambda_answer_not_a_bare_gateway_404():
    routes = _terraform_routes()

    for route in api_handler._RETIRED_ROUTES:
        assert route in routes, f"{route} must stay in api_routes (removing it would delete the live gateway route)"


def test_retired_routes_have_no_data_handler_and_the_removed_summary_route_is_fully_gone():
    routes = _terraform_routes()

    assert set(api_handler._RETIRED_ROUTES) == {
        "GET /creators/{creatorId}/trending",
        "GET /organizations/{organization}/trending",
        "GET /leaderboard",
        "GET /organizations/{organization}/leaderboard",
        "GET /topics/{topic}/leaderboard",
        "GET /recent-streams",  # a per-request Holodex proxy, retired: it bypassed the shared 10-minute live snapshot
    }
    assert not set(api_handler._RETIRED_ROUTES) & set(api_handler._ROUTES)
    assert "GET /creators/{creatorId}/summary" not in routes
    assert "GET /creators/{creatorId}/summary" not in api_handler._ROUTES
    assert "GET /creators/{creatorId}/summary" not in api_handler._RETIRED_ROUTES


# --- R8B (AWS Cost Recovery): comparison routes must no longer be exposed ----


def test_removed_comparison_routes_are_no_longer_exposed():
    routes = _terraform_routes()

    assert "GET /dashboard/comparison-items" not in routes
    assert "GET /dashboard/comparison-data" not in routes
    assert "GET /dashboard/comparison-items" not in api_handler._ROUTES
    assert "GET /dashboard/comparison-data" not in api_handler._ROUTES
