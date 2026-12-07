"""Async client for the part of the boat API that the Harbor adapter uses."""

from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

DEFAULT_BASE_URL = "https://boat.dev/api/v1"
_RETRY_STATUS = {429, 503}
_MAX_RETRY_WAIT_SEC = 600.0
_READY_STATES = {"ready", "idle", "running"}
_DEAD_STATES = {"error", "cancelled", "archiving", "archived"}
# The API holds a command for at most 600 s. Longer commands run detached.
_SYNC_COMMAND_MAX_SEC = 600
_TRANSPORT_ERRORS = (httpx.TransportError,)


class BoatApiError(RuntimeError):
    def __init__(self, status: int, code: str, message: str, body: Any = None):
        super().__init__(f"boat API {status} {code}: {message}")
        self.status = status
        self.code = code
        self.body = body


class CommandTimeout(RuntimeError):
    pass


class BoatClient:
    """One HTTP connection pool for one environment.

    Every call retries on 429 and 503 after ``Retry-After``. Calls that are
    safe to send twice also retry on a lost connection.
    """

    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE_URL) -> None:
        self._base_url = base_url.rstrip("/")
        # The key goes only to the API, never to a signed file URL.
        self._auth = {"Authorization": f"Bearer {api_key}"}
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=15.0))

    async def aclose(self) -> None:
        await self._http.aclose()

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: Any = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        idempotent: bool | None = None,
    ) -> dict[str, Any]:
        """Send one API call. ``idempotent`` defaults to True for all but POST."""
        if idempotent is None:
            idempotent = method != "POST"
        deadline = time.monotonic() + _MAX_RETRY_WAIT_SEC
        attempt = 0
        while True:
            attempt += 1
            try:
                response = await self._http.request(
                    method,
                    f"{self._base_url}{path}",
                    json=json,
                    params=params,
                    headers={**self._auth, **(headers or {})},
                    timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT,
                )
            except _TRANSPORT_ERRORS:
                if not idempotent or time.monotonic() > deadline:
                    raise
                await asyncio.sleep(min(2.0**attempt, 15.0))
                continue
            try:
                body = response.json() if response.content else {}
            except ValueError:
                body = {"message": response.text[:500]}
            if response.status_code < 400:
                return body
            error = body.get("error") if isinstance(body, dict) else None
            detail = error if isinstance(error, dict) else body
            code = str(
                (detail.get("code") if isinstance(detail, dict) else None)
                or (error if isinstance(error, str) else None)
                or body.get("code")
                or "error"
            )
            message = str(
                (detail.get("message") if isinstance(detail, dict) else None)
                or body.get("message")
                or response.reason_phrase
            )
            retryable = response.status_code in _RETRY_STATUS or (
                response.status_code == 409
                and (code in {"boat_starting", "idempotency_in_progress"})
            )
            # A full "at once" limit does not clear by itself in seconds, but
            # other trials of the same job end and free a place: keep waiting.
            if retryable and time.monotonic() < deadline:
                wait = _retry_after(response, body, attempt)
                await asyncio.sleep(min(wait, max(deadline - time.monotonic(), 0.1)))
                continue
            raise BoatApiError(response.status_code, code, message, body)

    # ── Sandboxes ────────────────────────────────────────────────────────

    async def create_sandbox(self, body: dict[str, Any]) -> dict[str, Any]:
        # The same key on every retry: a lost answer never makes two sandboxes.
        answer = await self.request(
            "POST",
            "/sandboxes",
            json=body,
            headers={"Idempotency-Key": str(uuid.uuid4())},
            idempotent=True,
        )
        return answer["sandbox"]

    async def wait_ready(self, sandbox_id: str, timeout_sec: float = 600.0) -> None:
        deadline = time.monotonic() + timeout_sec
        while True:
            sandbox = (await self.request("GET", f"/sandboxes/{sandbox_id}"))["sandbox"]
            state = sandbox.get("state")
            if state in _READY_STATES:
                return
            if state in _DEAD_STATES:
                raise RuntimeError(f"Sandbox {sandbox_id} is {state}, not ready")
            if time.monotonic() > deadline:
                raise TimeoutError(f"Sandbox {sandbox_id} is still {state}")
            await asyncio.sleep(1.0)

    async def list_sandbox_ids(self, label: str) -> list[str]:
        answer = await self.request("GET", "/sandboxes", params={"label": label})
        return [sandbox["id"] for sandbox in answer.get("sandboxes", [])]

    async def delete_sandbox(self, sandbox_id: str) -> None:
        try:
            await self.request(
                "DELETE",
                f"/sandboxes/{sandbox_id}",
                headers={"X-Ascii-Confirm-Delete": sandbox_id},
            )
        except BoatApiError as error:
            if error.status != 404:
                raise

    async def stop_sandbox(self, sandbox_id: str) -> None:
        await self.request("POST", f"/sandboxes/{sandbox_id}/stop", idempotent=True)

    # ── Network policy ───────────────────────────────────────────────────

    async def set_network(
        self, sandbox_id: str, mode: str, allow: list[str], timeout_sec: float = 120.0
    ) -> None:
        """Set the outbound policy and wait until the host enforces it."""
        body: dict[str, Any] = {"mode": mode}
        if allow:
            body["allow"] = allow
        path = f"/sandboxes/{sandbox_id}/network"
        network = (await self.request("PUT", path, json=body))["network"]
        deadline = time.monotonic() + timeout_sec
        while network.get("status") == "pending":
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f"Network policy {mode!r} is still pending on {sandbox_id}"
                )
            await asyncio.sleep(1.0)
            network = (await self.request("GET", path))["network"]

    # ── Saved snapshots ──────────────────────────────────────────────────

    async def saved_snapshot_status(self, name: str) -> str | None:
        try:
            answer = await self.request("GET", f"/saved-snapshots/{name}")
        except BoatApiError as error:
            if error.status == 404:
                return None
            raise
        return answer["snapshot"]["status"]

    async def save_snapshot(
        self, sandbox_id: str, name: str, timeout_sec: float = 1800.0
    ) -> None:
        await self.request(
            "POST",
            "/saved-snapshots",
            json={"sandboxId": sandbox_id, "name": name},
            idempotent=True,
        )
        deadline = time.monotonic() + timeout_sec
        while True:
            status = await self.saved_snapshot_status(name)
            if status == "ready":
                return
            if status != "saving":
                raise RuntimeError(f"Saved snapshot {name} is {status}")
            if time.monotonic() > deadline:
                raise TimeoutError(f"Saved snapshot {name} is still saving")
            await asyncio.sleep(2.0)

    # ── Commands ─────────────────────────────────────────────────────────

    async def run(
        self,
        sandbox_id: str,
        command: str,
        *,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
    ) -> tuple[int, str, str]:
        """Run a command as root. Return (exit code, stdout, stderr).

        Raise ``CommandTimeout`` when the command runs longer than ``timeout_sec``.
        """
        body: dict[str, Any] = {"command": command, "user": "root"}
        if env:
            body["env"] = env
        path = f"/sandboxes/{sandbox_id}/commands"
        if timeout_sec is not None and timeout_sec <= _SYNC_COMMAND_MAX_SEC:
            body["timeoutSeconds"] = max(int(timeout_sec), 1)
            answer = await self.request(
                "POST", path, json=body, timeout=timeout_sec + 60.0
            )
            if answer.get("timedOut"):
                raise CommandTimeout(f"Command timed out after {timeout_sec} seconds")
            return _result(answer)

        body["detached"] = True
        process = (await self.request("POST", path, json=body))["processId"]
        deadline = None if timeout_sec is None else time.monotonic() + timeout_sec
        delay = 0.25
        while True:
            answer = await self.request("GET", f"{path}/{process}")
            if not answer.get("running"):
                return _result(answer)
            if deadline is not None and time.monotonic() > deadline:
                await self.request("DELETE", f"{path}/{process}")
                raise CommandTimeout(f"Command timed out after {timeout_sec} seconds")
            await asyncio.sleep(delay)
            delay = min(delay * 1.5, 5.0)

    # ── Files (under /tmp or /home/user only) ────────────────────────────

    async def upload(self, sandbox_id: str, source: Path, target: str) -> None:
        url = await self._file_url(sandbox_id, "upload-url", target)
        response = await self._http.put(url, content=source.read_bytes(), timeout=600.0)
        response.raise_for_status()

    async def download(self, sandbox_id: str, source: str, target: Path) -> None:
        url = await self._file_url(sandbox_id, "download-url", source)
        target.parent.mkdir(parents=True, exist_ok=True)
        async with self._http.stream("GET", url, timeout=600.0) as response:
            response.raise_for_status()
            with target.open("wb") as handle:
                async for chunk in response.aiter_bytes():
                    handle.write(chunk)

    async def _file_url(self, sandbox_id: str, kind: str, path: str) -> str:
        answer = await self.request(
            "POST",
            f"/sandboxes/{sandbox_id}/files/{kind}",
            json={"path": path},
            idempotent=True,
        )
        return answer["url"]


def _result(answer: dict[str, Any]) -> tuple[int, str, str]:
    code = answer.get("exitCode")
    # No exit code means a signal killed the command.
    return (
        137 if code is None else int(code),
        answer.get("stdout") or "",
        answer.get("stderr") or "",
    )


def _retry_after(response: httpx.Response, body: Any, attempt: int) -> float:
    for value in (
        response.headers.get("Retry-After"),
        body.get("retryAfterSeconds") if isinstance(body, dict) else None,
        body.get("retryAfter") if isinstance(body, dict) else None,
    ):
        try:
            return max(float(value), 0.5)
        except (TypeError, ValueError):
            continue
    return min(2.0**attempt, 30.0)
