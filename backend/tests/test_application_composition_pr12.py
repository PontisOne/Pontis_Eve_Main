import ast
from pathlib import Path


def test_application_composition_has_no_server_import():
    source = Path(__file__).resolve().parents[1].joinpath("app", "application.py")
    tree = ast.parse(source.read_text(encoding="utf-8"))
    imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module)
    assert all(name != "server" and not name.startswith("server.") for name in imports)


def test_application_routes_and_lifecycle_are_registered_once():
    import server

    application_routes = [
        (method, route.path)
        for route in server.app.routes
        if route.path.startswith("/api/") or route.path == "/internal/test/reset-candidate"
        for method in (route.methods or set())
        if method not in {"HEAD", "OPTIONS"}
    ]
    assert len(application_routes) == 62
    assert len(set(application_routes)) == 62

    startup_names = [handler.__name__ for handler in server.app.router.on_startup]
    shutdown_names = [handler.__name__ for handler in server.app.router.on_shutdown]
    assert startup_names.count("on_startup") == 1
    assert shutdown_names.count("on_shutdown") == 1

    middleware_names = [
        getattr(entry.kwargs.get("dispatch"), "__name__", None)
        for entry in server.app.user_middleware
    ]
    assert middleware_names == [
        None,
        "add_security_headers",
        "enforce_candidate_route_ownership",
        "protect_resume_processing",
        "reject_empty_voice_transcript_early",
    ]
