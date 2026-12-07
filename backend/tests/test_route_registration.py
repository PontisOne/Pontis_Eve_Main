from __future__ import annotations


def test_profile_routes_are_registered_under_api_prefix_without_duplicates():
    import server

    profile_routes = [
        route
        for route in server.app.routes
        if route.path.startswith("/api/candidate/{candidate_id}/profile")
    ]
    route_keys = [
        (route.path, tuple(sorted(route.methods or ())))
        for route in profile_routes
    ]

    assert ("/api/candidate/{candidate_id}/profile", ("GET",)) in route_keys
    assert ("/api/candidate/{candidate_id}/profile", ("PUT",)) in route_keys
    assert route_keys.count(("/api/candidate/{candidate_id}/profile", ("GET",))) == 1
    assert route_keys.count(("/api/candidate/{candidate_id}/profile", ("PUT",))) == 1
    assert not any(
        route.path.startswith("/candidate/{candidate_id}/profile")
        for route in server.app.routes
    )
