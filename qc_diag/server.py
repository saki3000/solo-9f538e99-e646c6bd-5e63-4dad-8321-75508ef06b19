#!/usr/bin/env python3
"""Quality-control grading plugin hot-swap diagnostic API.

Runs fully in-process: the plugin is dlopen()ed into this interpreter, the
caller's dispatch/complete/swap order is replayed deterministically, and
completed batches are handed out in completion order.  See README.md for the
wire protocol.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qc_diag import __version__, replay as replay_mod  # noqa: E402
from qc_diag.replay import (
    MAX_BACKLOG,
    MAX_BATCHES,
    Replay,
    ReplayError,
    ReplayNotFound,
    StateError,
)


class ReplayRegistry:
    def __init__(self, samples_dir: str, default_plugin: str, workdir: str):
        self.samples_dir = os.path.abspath(samples_dir)
        self.default_plugin = default_plugin
        self.workdir = workdir
        self._lock = threading.Lock()
        self._replays: dict[str, Replay] = {}

    def create(self, payload: dict) -> Replay:
        timeline = payload.get("timeline")
        if timeline is None and "events" in payload:
            timeline = payload["events"]
        if timeline is None:
            raise ReplayError("timeline is required")

        plugin_path = payload.get("plugin_path") or self.default_plugin
        plugin_path = self._resolve_plugin(plugin_path)

        replay_id = payload.get("replay_id")
        if isinstance(replay_id, str):
            replay_id = replay_id.strip() or None
        if replay_id is not None and (
            not isinstance(replay_id, str) or len(replay_id) > 64
        ):
            raise ReplayError("replay_id must be a short string")

        with self._lock:
            if replay_id and replay_id in self._replays:
                raise ReplayError(f"replay_id {replay_id!r} already exists")
            # A replay needs a private directory because it owns the live
            # plugin path and the snapshot files loaded from it.
            rid = replay_id or uuid.uuid4().hex[:12]
            rdir = os.path.join(self.workdir, rid)
            os.makedirs(rdir, exist_ok=True)
            live = os.path.join(rdir, os.path.basename(plugin_path))
            with open(plugin_path, "rb") as src, open(live, "wb") as out:
                out.write(src.read())
            # Resolve swap sources relative to the samples directory.
            timeline = [dict(step) for step in timeline]
            for step in timeline:
                if step.get("type") == "swap" and step.get("source"):
                    step["source"] = self._resolve_plugin(step["source"])
                elif step.get("type") == "swap" and step.get("from"):
                    step["source"] = self._resolve_plugin(step["from"])
            try:
                rp = Replay(
                    plugin_path=live,
                    timeline=timeline,
                    workdir=os.path.join(rdir, "work"),
                    replay_id=rid,
                    auto_start=bool(payload.get("auto_start", True)),
                    journal_path=os.path.join(rdir, "replay.jsonl"),
                )
            except Exception:
                _cleanup(rdir)
                raise
            self._replays[rid] = rp
            return rp

    def _resolve_plugin(self, path: str) -> str:
        path = os.path.expanduser(str(path))
        if not os.path.isabs(path):
            path = os.path.join(self.samples_dir, path)
        if not os.path.isfile(path):
            raise ReplayError(f"plugin file not found: {path}")
        return path

    def get(self, replay_id: str) -> Replay:
        with self._lock:
            rp = self._replays.get(replay_id)
        if rp is None:
            raise ReplayNotFound(f"unknown replay {replay_id!r}")
        return rp

    def all(self) -> list[dict]:
        with self._lock:
            return [rp.stats_view() for rp in self._replays.values()]

    def close_all(self) -> None:
        with self._lock:
            for rp in self._replays.values():
                try:
                    rp.close()
                except Exception:
                    pass
            self._replays.clear()


def _cleanup(path: str) -> None:
    import shutil

    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception:
        pass


class Handler(BaseHTTPRequestHandler):
    server_version = "qc-diag/" + __version__
    protocol_version = "HTTP/1.1"

    # -- helpers ---------------------------------------------------------
    @property
    def registry(self) -> ReplayRegistry:
        return self.server.registry  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        if not getattr(self.server, "quiet", False):
            sys.stderr.write(
                "%s - - [%s] %s\n"
                % (self.address_string(), self.log_date_time_string(), fmt % args)
            )

    def _send(self, status: int, body: Any, extra_headers: Optional[dict] = None):
        if isinstance(body, (dict, list)):
            payload = json.dumps(body, ensure_ascii=False, indent=2).encode()
            ctype = "application/json; charset=utf-8"
        else:
            payload = b"" if body is None else str(body).encode()
            ctype = "text/plain; charset=utf-8"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def _read_json(self) -> dict:
        if self.command == "GET":
            return {}
        length = int(self.headers.get("Content-Length") or 0)
        if length > 2 * 1024 * 1024:
            raise ReplayError("request body too large")
        if not length:
            return {}
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError as exc:
            raise ReplayError(f"invalid JSON body: {exc}") from None
        if not isinstance(payload, dict):
            raise ReplayError("JSON body must be an object")
        return payload

    def _dispatch(self, method: str) -> None:
        try:
            self._route(method)
        except ReplayNotFound as exc:
            self._send(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except StateError as exc:
            self._send(HTTPStatus.CONFLICT, {"error": str(exc)})
        except ReplayError as exc:
            self._send(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:  # pragma: no cover - defensive
            self._send(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": f"{type(exc).__name__}: {exc}"},
            )

    def do_GET(self):  # noqa: N802
        self._dispatch("GET")

    def do_POST(self):  # noqa: N802
        self._dispatch("POST")

    # -- routes ----------------------------------------------------------
    def _route(self, method: str) -> None:
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        parts = [p for p in path.split("/") if p]

        if method == "GET" and (path == "/" or parts[:1] == ["health"]):
            return self._send(HTTPStatus.OK, self._health())
        if parts[0] == "samples" and method == "GET":
            return self._send(HTTPStatus.OK, {"samples": self._samples()})
        if parts[0] != "replays":
            raise ReplayNotFound(f"no route for {path}")

        if method == "POST" and len(parts) == 2 and parts[1] == "batch":
            return self._create_batch()
        if method == "GET" and len(parts) == 1:
            return self._send(HTTPStatus.OK, {"replays": self.registry.all()})

        rid = parts[1]
        rest = parts[2:]
        rp = self.registry.get(rid)
        if method == "GET" and not rest:
            return self._send(HTTPStatus.OK, rp.state())
        if method == "GET" and rest == ["results"]:
            return self._get_results(rp)
        if method == "POST" and rest == ["claim"]:
            return self._claim(rp)
        if method == "POST" and rest == ["advance"]:
            body = self._read_json()
            step = body.get("steps")
            if step is not None and (not isinstance(step, int) or step < 1):
                raise ReplayError("steps must be a positive integer")
            return self._send(HTTPStatus.OK, rp.advance(max_events=step))
        if method == "GET" and rest == ["stats"]:
            return self._send(HTTPStatus.OK, rp.stats_view())
        if method == "POST" and rest == ["close"]:
            with self.registry._lock:
                self.registry._replays.pop(rid, None)
            rp.close()
            return self._send(HTTPStatus.OK, {"closed": rid})
        raise ReplayNotFound(f"no route for {method} {path}")

    def _health(self) -> dict:
        return {
            "ok": True,
            "service": "qc-grading-diagnostic",
            "version": __version__,
            "pid": os.getpid(),
            "limits": {"max_batches": MAX_BATCHES, "backlog_capacity": MAX_BACKLOG},
            "endpoints": [
                "GET /health",
                "GET /samples",
                "POST /replays/batch",
                "GET /replays",
                "GET /replays/{id}",
                "GET /replays/{id}/results?limit=N",
                "POST /replays/{id}/claim  {\"max\": N}",
                "POST /replays/{id}/advance  {\"steps\": N}",
                "GET /replays/{id}/stats",
                "POST /replays/{id}/close",
            ],
        }

    def _samples(self) -> list[dict]:
        out = []
        for name in sorted(os.listdir(self.registry.samples_dir)):
            full = os.path.join(self.registry.samples_dir, name)
            if name.endswith(".so") and os.path.isfile(full):
                try:
                    with open(full, "rb") as fh:
                        bid = _build_id(fh.read())
                except Exception:
                    bid = None
                out.append({"name": name, "path": full, "build_id": bid})
        return out

    def _create_batch(self) -> None:
        body = self._read_json()
        rp = self.registry.create(body)
        self._send(
            HTTPStatus.CREATED,
            {"replay_id": rp.id, "state": rp.state()},
            {"Location": f"/replays/{rp.id}"},
        )

    def _get_results(self, rp: Replay) -> None:
        limit = None
        if "?" in self.path:
            query = self.path.split("?", 1)[1]
            for pair in query.split("&"):
                key, _, value = pair.partition("=")
                if key == "limit" and value:
                    try:
                        limit = int(value)
                    except ValueError:
                        raise ReplayError("limit must be an integer") from None
                    if limit < 0:
                        raise ReplayError("limit must be >= 0")
        results = rp.results(limit)
        self._send(
            HTTPStatus.OK,
            {"replay_id": rp.id, "count": len(results), "results": results},
        )

    def _claim(self, rp: Replay) -> None:
        body = self._read_json()
        max_results = body.get("max", body.get("count", 1))
        if isinstance(max_results, bool) or not isinstance(max_results, int):
            raise ReplayError("max must be an integer")
        if max_results < 1:
            raise ReplayError("max must be >= 1")
        if max_results > MAX_BATCHES:
            raise ReplayError(f"max must be <= {MAX_BATCHES}")
        results = rp.claim(max_results=max_results)
        state = rp.state()
        self._send(
            HTTPStatus.OK,
            {
                "replay_id": rp.id,
                "count": len(results),
                "results": results,
                "paused": rp.paused,
                "failed": state["failed"],
                "failure": state["failure"],
                "done": rp.done,
                "backlog": state["backlog"],
                "state": state["state"],
            },
        )


def _build_id(payload: bytes) -> Optional[str]:
    from qc_diag import elf

    return elf.parse_build_id(payload)


def default_samples_dir() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(here, "samples"),
        os.path.join(os.path.dirname(here), "samples"),
    ]
    for cand in candidates:
        if os.path.isdir(cand) and any(
            f.endswith(".so") for f in os.listdir(cand)
        ):
            return cand
    return candidates[0]


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=os.environ.get("QC_HOST", "127.0.0.1"))
    parser.add_argument(
        "--port", type=int, default=int(os.environ.get("QC_PORT", "8099"))
    )
    parser.add_argument(
        "--plugin",
        default=os.environ.get("QC_PLUGIN"),
        help="default live plugin path (file operators replace)",
    )
    parser.add_argument(
        "--samples-dir",
        default=os.environ.get("QC_SAMPLES_DIR") or default_samples_dir(),
    )
    parser.add_argument(
        "--workdir",
        default=os.environ.get("QC_WORKDIR"),
        help="scratch directory for snapshots (default: temporary)",
    )
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    samples_dir = os.path.abspath(args.samples_dir)
    plugin = args.plugin
    if not plugin:
        plugin = os.path.join(samples_dir, "libqc_grader-v1.so")
    if not os.path.isfile(plugin):
        print(f"error: default plugin not found: {plugin}", file=sys.stderr)
        return 2

    workdir = args.workdir
    if not workdir:
        workdir = tempfile.mkdtemp(prefix="qc-diag-")
    else:
        os.makedirs(workdir, exist_ok=True)

    registry = ReplayRegistry(samples_dir, os.path.abspath(plugin), workdir)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.registry = registry  # type: ignore[attr-defined]
    server.quiet = args.quiet  # type: ignore[attr-defined]
    server.daemon_threads = True
    print(
        f"qc-diag listening on http://{args.host}:{args.port} "
        f"(samples={samples_dir}, plugin={os.path.abspath(plugin)}, "
        f"workdir={workdir})",
        file=sys.stderr,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        registry.close_all()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
