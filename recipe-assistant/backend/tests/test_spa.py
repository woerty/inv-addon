"""How the backend serves the frontend: every route gets index.html with the
app's base path in it, files are served as files, unknown API paths are 404s."""

import pytest

INDEX = """<!DOCTYPE html>
<html lang="de">
  <head>
    <meta charset="UTF-8" />
    <script type="module" src="./assets/app.js"></script>
  </head>
  <body><div id="root"></div></body>
</html>
"""


@pytest.fixture(autouse=True)
def frontend(tmp_path, monkeypatch):
    """A built frontend of our own, in place of frontend/build."""
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text(INDEX, encoding="utf-8")
    (tmp_path / "assets" / "app.js").write_text("console.log('app')", encoding="utf-8")
    monkeypatch.setattr("app.main.FRONTEND_DIR", tmp_path)
    return tmp_path


@pytest.mark.parametrize("path", ["/", "/index.html", "/essen/gerichte"])
async def test_every_route_gets_index_with_root_base(client, path):
    resp = await client.get(path)

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
    assert resp.headers["cache-control"] == "no-cache"
    # Before anything the browser resolves against it.
    assert resp.text.index('<base href="/">') < resp.text.index("./assets/app.js")
    assert '<div id="root"></div>' in resp.text


@pytest.mark.parametrize("path", ["/api/hassio_ingress/abc", "/api/hassio_ingress/abc/"])
async def test_ingress_path_becomes_the_base(client, path):
    resp = await client.get("/essen/gerichte", headers={"X-Ingress-Path": path})

    assert '<base href="/api/hassio_ingress/abc/">' in resp.text


@pytest.mark.parametrize("path", [
    '"><script>',
    '/abc"><script>',
    "https://evil.example",
    "//evil",  # a host, to the browser
    "abc",
    "",
])
async def test_hostile_ingress_path_is_ignored(client, path):
    resp = await client.get("/essen/gerichte", headers={"X-Ingress-Path": path})

    assert resp.status_code == 200
    assert '<base href="/">' in resp.text
    assert resp.text.count("<base") == 1
    assert resp.text.count("<script") == 1


async def test_assets_are_served_as_files(client):
    resp = await client.get("/assets/app.js")

    assert resp.status_code == 200
    assert resp.text == "console.log('app')"
    assert "javascript" in resp.headers["content-type"]
    assert "cache-control" not in resp.headers  # hashed names: cached as the browser likes


@pytest.mark.parametrize("path", ["/api/nope", "/api/", "/api", "/api/inventory/nope/nope"])
async def test_unknown_api_path_is_json_404(client, path):
    resp = await client.get(path)

    assert resp.status_code == 404
    assert resp.headers["content-type"] == "application/json"
    assert resp.json() == {"detail": "Not Found"}


async def test_page_whose_name_starts_like_api_is_a_page(client):
    assert '<base href="/">' in (await client.get("/apis")).text


async def test_without_a_build_every_page_is_404(client, frontend):
    (frontend / "index.html").unlink()

    assert (await client.get("/essen/gerichte")).status_code == 404
