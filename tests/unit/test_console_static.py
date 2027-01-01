"""Phase 13a: /console static serving and the security headers on /console and /admin."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.security_headers import CONSOLE_CSP
from tests.unit.conftest import DATA_SCIENCE_KEY

PLACEHOLDER = Path(__file__).resolve().parents[2] / "app" / "console"


def _assert_console_headers(response):
    assert response.headers["content-security-policy"] == CONSOLE_CSP
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"


@pytest.mark.parametrize(
    "path",
    [
        "/console",
        "/console/",
        "/console/teams",
        "/console/teams/data-science",
        "/console/pricing/openai:gpt-5.6-sol",  # a dot in an id is not a file extension
    ],
)
def test_screens_get_the_index_page(client, path):
    response = client.get(path)
    assert response.status_code == 200 and "Gateway console" in response.text
    assert response.headers["cache-control"] == "no-cache"
    _assert_console_headers(response)


def test_everything_the_placeholder_links_to_is_served(client):
    links = re.findall(r'(?:href|src)="(/console/[^"]+)"', (PLACEHOLDER / "index.html").read_text())
    assert links and all(client.get(link).status_code == 200 for link in links), links


def test_the_placeholder_stylesheet_is_revalidated(client):
    """Its name has no content hash, so a browser must not keep it past a release."""
    response = client.get("/console/console.css")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/css")
    assert response.headers["cache-control"] == "no-cache"


def test_nothing_under_assets_in_the_placeholder_is_cached_for_a_year_without_a_hash():
    unhashed = [p.name for p in (PLACEHOLDER / "assets").rglob("*") if p.is_file()]
    assert not unhashed, "only a build that hashes file names may write to assets/"


@pytest.mark.parametrize(
    "path",
    [
        "/console/assets/missing.js",
        "/console/missing.css",
        "/console/assets/nothing",
        "/console/api/session",  # reserved for sign-in
        "/console/%2e%2e%2fcore%2fconfig.py",
        "/console/%2e%2e/%2e%2e/requirements.txt",
        "/console/%2fetc%2fpasswd",
        "/console/assets/%00.js",
        "/console/" + "a" * 5000,
    ],
)
def test_what_is_not_there_or_outside_the_folder_is_not_served(client, path):
    response = client.get(path)
    assert response.status_code == 404, path
    assert "root:" not in response.text and "GatewaySettings" not in response.text
    _assert_console_headers(response)


def test_the_placeholder_has_no_inline_script_or_style_for_the_policy_to_block():
    html = (PLACEHOLDER / "index.html").read_text()
    assert not re.search(r"<style|<script(?![^>]*\ssrc=)|\sstyle=|\son\w+=", html)


def _client_for(monkeypatch, fake_redis, **env):
    from app.main import create_app

    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return TestClient(create_app(redis_client=fake_redis))


def test_built_assets_are_served_for_long_term_caching(monkeypatch, fake_redis, tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<title>built</title>")
    (tmp_path / "assets" / "index-3f9a1c.css").write_text("body{}")
    with _client_for(monkeypatch, fake_redis, CONSOLE_DIR=str(tmp_path)) as client:
        response = client.get("/console/assets/index-3f9a1c.css")
    assert response.status_code == 200 and "immutable" in response.headers["cache-control"]


def test_a_symlink_out_of_the_console_folder_is_not_followed(monkeypatch, fake_redis, tmp_path):
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_text("<title>built</title>")
    (tmp_path / "secret.txt").write_text("do-not-serve")
    os.symlink(tmp_path / "secret.txt", site / "leak.txt")
    with _client_for(monkeypatch, fake_redis, CONSOLE_DIR=str(site)) as client:
        assert "built" in client.get("/console").text
        response = client.get("/console/leak.txt")
    assert response.status_code == 404 and "do-not-serve" not in response.text


def test_the_console_can_be_turned_off(monkeypatch, fake_redis):
    with _client_for(monkeypatch, fake_redis, CONSOLE_ENABLED="false") as client:
        assert client.get("/console").status_code == 404


def test_admin_responses_are_never_cached_including_errors(client, admin_headers):
    for response in (
        client.get("/admin/teams", headers=admin_headers),
        client.get("/admin/teams"),  # 401
        client.get("/admin/teams/nobody", headers=admin_headers),  # 404
        client.patch("/admin/limits/data-science", json={"rpm_cap": -1}, headers=admin_headers),  # 422
    ):
        assert response.headers["cache-control"] == "no-store", response.status_code


def test_other_routes_are_left_alone(client):
    for response in (
        client.get("/livez"),
        client.post("/v1/chat/completions", json={}, headers={"X-Gateway-API-Key": DATA_SCIENCE_KEY}),
    ):
        assert "content-security-policy" not in response.headers
        assert response.headers.get("cache-control") != "no-store"
