"""Exercise the Compose services with disposable databases and source fixtures."""

from __future__ import annotations

import json
import os
import queue
import socket
import subprocess
import threading
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from uuid import uuid4


def run(*args: str, capture: bool = False, data: str | None = None) -> str:
    result = subprocess.run(
        args,
        input=data,
        encoding="utf-8",
        text=True,
        stdout=subprocess.PIPE if capture else None,
        check=True,
    )
    return result.stdout or ""


def port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def request(port_number: int, path: str, method: str = "GET") -> Any:
    req = urllib.request.Request(f"http://127.0.0.1:{port_number}{path}", method=method)
    with urllib.request.urlopen(req, timeout=30) as response:
        data = response.read()
        return json.loads(data) if data else None


def check_frontend_browser(web: int, mode: str) -> None:
    """Exercise the running Next frontend and its installed FastAPI backend."""
    script = (
        Path(__file__).resolve().parents[2] / "frontend/tests/installed-browser.mjs"
    )
    run("node", str(script), f"http://127.0.0.1:{web}", mode)


def check_mcp(
    command: list[str],
    *,
    expected_status: str,
    ticker: str | None = None,
    setup_edition: str = "backend",
) -> None:
    """Exercise the installed stdio command using only the Python standard library."""
    process = subprocess.Popen(
        [*command, "mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding="utf-8",
        text=True,
    )
    assert process.stdin is not None
    assert process.stdout is not None
    lines: queue.Queue[str] = queue.Queue()

    def read_output() -> None:
        assert process.stdout is not None
        for line in process.stdout:
            lines.put(line)
        lines.put("")

    thread = threading.Thread(target=read_output, daemon=True)
    thread.start()

    def send(message: dict[str, Any]) -> None:
        assert process.stdin is not None
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()

    def call(identifier: int, method: str, params: dict[str, Any]) -> Any:
        send({"jsonrpc": "2.0", "id": identifier, "method": method, "params": params})
        while True:
            line = lines.get(timeout=60)
            assert line, f"MCP exited unexpectedly: {process.poll()}"
            response = json.loads(line)
            if response.get("id") == identifier:
                assert "error" not in response, response
                return response["result"]

    try:
        initialized = call(
            1,
            "initialize",
            {
                "protocolVersion": "2026-07-28",
                "capabilities": {},
                "clientInfo": {"name": "smaug-installer-smoke", "version": "1"},
            },
        )
        assert initialized["serverInfo"]["name"] == "smaug"
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        discovered = call(2, "tools/list", {})
        assert {"get_setup_guide", "get_service_status", "list_portfolio"} <= {
            tool["name"] for tool in discovered["tools"]
        }
        guide = call(
            3,
            "tools/call",
            {
                "name": "get_setup_guide",
                "arguments": {"platform": "linux", "edition": setup_edition},
            },
        )
        assert not guide.get("isError", False), guide
        assert "docker compose" in guide["structuredContent"]["markdown"]
        resource = call(
            4, "resources/read", {"uri": f"smaug://setup/linux/{setup_edition}"}
        )
        assert resource["contents"][0]["text"] == guide["structuredContent"]["markdown"]
        status = call(5, "tools/call", {"name": "get_service_status", "arguments": {}})
        assert not status.get("isError", False), status
        assert status["structuredContent"]["status"] == expected_status, status
        if ticker is not None:
            portfolio = call(
                6, "tools/call", {"name": "list_portfolio", "arguments": {}}
            )
            assert not portfolio.get("isError", False), portfolio
            assert any(
                row["ticker"] == ticker
                for row in portfolio["structuredContent"]["items"]
            )
            if expected_status == "ready":
                analysis = call(
                    7,
                    "tools/call",
                    {"name": "get_ticker_analysis", "arguments": {"ticker": ticker}},
                )
                assert not analysis.get("isError", False), analysis
                assert analysis["structuredContent"]["ticker"] == ticker
    finally:
        process.stdin.close()
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.terminate()
            process.wait(timeout=15)
        process.stdout.close()
        thread.join(timeout=5)
    assert process.returncode == 0


def verify_installation() -> None:
    root = Path(__file__).resolve().parents[2]
    assets = root / "scripts/compose-release"
    images = json.loads((root / "scripts/compose-release/images.json").read_bytes())
    for key, value in images.items():
        os.environ[f"SMAUG_{key.upper()}_IMAGE"] = value
    api, web = port(), port()
    while web == api:
        web = port()
    os.environ.update(API_PORT=str(api), WEB_PORT=str(web), AUTO_PRICE_REFRESH="false")
    compose = [
        "docker",
        "compose",
        "--project-name",
        f"smaug-ci-{uuid4().hex}",
        "--file",
        str(assets / "compose.yaml"),
        "--profile",
        "full",
        "--profile",
        "tools",
    ]
    tool = [*compose, "run", "--rm", "--no-deps", "-T"]
    fixture = Path(__file__).with_name("source_fixture.py").read_text("utf-8")
    try:
        run(*compose, "up", "-d", "--wait", "mongo", "postgres")
        run(*tool, "migrate")
        run(
            *tool,
            "--entrypoint",
            "python",
            "cli",
            "-",
            "prepare",
            "--state-file",
            "/data/cache/preparation.json",
            data=fixture,
        )
        run(*compose, "up", "-d", "--wait", "api")
        assert request(api, "/ready")["data"] == "prepared"
        assert request(api, "/health")["commit"] == os.environ["GITHUB_SHA"]
        assert request(api, "/analysis/PETR4")
        coverage = run(
            *tool, "cli", "doctor", "--ticker", "PETR4", "--verbose", capture=True
        )
        assert "PETR4 [" in coverage
        assert "no persisted analysis" not in coverage
        assert "roe" in run(*tool, "cli", "formulas", capture=True)
        assert request(api, "/portfolio/PETR4", "POST")["ticker"] == "PETR4"
        check_mcp(tool, expected_status="ready", ticker="PETR4")
        # Check retention before exercising a restart.
        subprocess.run(
            [
                *compose,
                "run",
                "--rm",
                "--no-deps",
                "-T",
                "--entrypoint",
                "python",
                "cli",
                "-c",
                """
import asyncio, os
from pathlib import Path
from pymongo import AsyncMongoClient
async def verify():
    for root in ("/data/sources", "/data/cache/cvm", "/data/cache/b3"):
        remaining = [str(p) for p in Path(root).rglob("*")
                     if p.is_file() and p.suffix.lower() in {".zip", ".csv", ".json"}]
        assert not remaining, remaining
    client = AsyncMongoClient(os.environ["MONGO_URI"])
    db = client["smaug"]
    assert await db.source_file_sessions.count_documents({"state": "cleaned"})
    assert not await db.source_file_sessions.count_documents(
        {"state": {"$in": ["active", "failed", "consumers_complete"]}})
    assert await db.source_acquisitions.count_documents({})
    assert await db.source_input_archives.count_documents({})
    await client.close()
asyncio.run(verify())
""",
            ],
            check=True,
        )
        # Upgrade a real populated legacy schema in a separate DB.
        # Do not require future migrations to support downgrades.
        legacy_db = "smaug_migration_test"
        subprocess.run(
            [
                *compose,
                "exec",
                "-T",
                "postgres",
                "createdb",
                "-U",
                "smaug",
                legacy_db,
            ],
            check=True,
        )
        migration = [
            *compose,
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "-e",
            f"POSTGRES_URI=postgresql+asyncpg://smaug:smaug@postgres:5432/{legacy_db}",
            "migrate",
            "upgrade",
        ]
        subprocess.run([*migration, "0043"], check=True)
        sql = "INSERT INTO portfolio(ticker, added_at) VALUES ('PETR4', now())"
        subprocess.run(
            [
                *compose,
                "exec",
                "-T",
                "postgres",
                "psql",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                "smaug",
                "-d",
                legacy_db,
                "-c",
                sql,
            ],
            check=True,
        )
        subprocess.run([*migration, "head"], check=True)
        result = subprocess.run(
            [
                *compose,
                "exec",
                "-T",
                "postgres",
                "psql",
                "-At",
                "-U",
                "smaug",
                "-d",
                legacy_db,
                "-c",
                "SELECT ticker FROM portfolio",
            ],
            text=True,
            capture_output=True,
            check=True,
        )
        assert result.stdout.strip() == "PETR4"

        run(*compose, "stop", "api")
        check_mcp(tool, expected_status="api_unavailable")
        run(*compose, "up", "-d", "--wait", "api", "frontend")
        check_mcp(tool, expected_status="ready", ticker="PETR4", setup_edition="full")
        with urllib.request.urlopen(
            f"http://127.0.0.1:{web}/ticker/PETR4", timeout=60
        ) as page:
            assert b"PETR4" in page.read()
        assert request(web, "/api/data-revision")["revision"]
        if os.environ.get("SMAUG_TEST_INSTALLED_BROWSER") == "1":
            check_frontend_browser(web, "online")
            run(*compose, "stop", "api")
            check_frontend_browser(web, "offline")
    finally:
        run(*compose, "down", "--volumes")


if __name__ == "__main__":
    verify_installation()
