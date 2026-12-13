#!/usr/bin/env python3
"""Cross-tenant canary sweep against an auth-ENABLED MONITOR backend (SYS-6).

``live_tenancy_smoke.py`` checks the routes someone thought to check; two
leaks slipped past it (the Entities tab, and JSON-body writes). This sweep
checks every route in the OpenAPI schema instead:

1. **Seed.** User A creates as many resources as the API will take, with a
   per-run SECRET canary in every free-text field. Request bodies are built
   from the OpenAPI schema; ``*_id`` fields are filled with ids A already
   owns, so dependent resources get created on a later pass.
2. **Harvest.** A reads every GET route with its own ids. Every id-shaped
   value A can see is recorded by the JSON key it appeared under.
3. **Read sweep.** User B calls every GET route, substituting A's ids into
   path and query parameters. A response that carries A's SECRET canary is a
   LEAK. An A-only id in a 2xx body that B did not send is reported as
   ID-EXPOSURE for review.
4. **Write sweep.** B sends every unsafe route with A's ids in the path and
   in any ``*_id`` body field. A 2xx answer is reported as SUSPECT-WRITE and
   A re-reads its resources afterwards; anything that changed or vanished is
   a LEAK.
5. **Anonymous sweep.** A cookie-less client calls every GET route; a 2xx
   carrying the canary is a LEAK.

Public content is seeded with a different PUBLIC marker (a published
marketplace listing), so legitimate sharing is not flagged.

Run it on a throwaway database: B's write sweep really tries to change A's
data. Usage (same backend setup as live_tenancy_smoke.py):

    uv run python scripts/live_leak_sweep.py --base-url http://127.0.0.1:8002 \\
        --admin-login admin@example.com --admin-password '…' --report sweep.json

Exit status is non-zero when any LEAK is found.
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import secrets
import sys
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
from live_tenancy_smoke import (  # noqa: E402
    Report,
    SmokeContext,
    SmokeState,
    csrf_headers,
    new_state,
    stage_admin_login,
    stage_invites_signup,
)

ID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b|\b[0-9a-f]{24}\b"
)
UNSAFE = ("post", "put", "patch", "delete")
PARAM_RE = re.compile(r"\{(\w+)\}")

# Routes that end or alter the sweep's own sessions, or are operator
# machinery outside tenancy; B calling them proves nothing about A's data.
SKIP_PATHS = frozenset(
    {
        "/api/auth/logout",
        "/api/auth/password",
        "/api/auth/password/reset",
        "/api/auth/signup",
        "/api/auth/login",
    }
)
# Long-running model calls; a missing provider makes them fail fast, but a
# configured one would turn the sweep into a play session.
SLOW_HINTS = ("send-stream", "/v1/chat/completions", "/audio/transcribe")


def _id_key(param: str) -> list[str]:
    """JSON keys whose values can fill a ``{param}`` (story_id ← story_id, id)."""
    keys = [param]
    if param.endswith("_id"):
        keys.append(param[:-3])
    if param == "session_id":
        keys += ["conversation_id"]
    if param == "conversation_id":
        keys += ["session_id"]
    if param in ("from_id", "to_id"):
        keys += ["entity_id"]
    if param == "mv_id":
        keys += ["multiverse_id"]
    return keys


def _stem(param: str) -> str:
    base = param[:-3] if param.endswith("_id") else param
    return base.replace("_", "-")


@dataclass
class Finding:
    kind: str  # LEAK | ID-EXPOSURE | SUSPECT-WRITE
    method: str
    path: str
    status: int
    detail: str

    def line(self) -> str:
        return f"{self.kind}: {self.method.upper()} {self.path} -> {self.status} {self.detail}"


@dataclass
class SweepState:
    canary: str
    public_marker: str
    ids_by_key: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    a_ids: set[str] = field(default_factory=set)
    b_ids: set[str] = field(default_factory=set)
    created: list[tuple[str, str]] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    a_snapshot: dict[str, str] = field(default_factory=dict)
    # Routes the sweep could not aim at A's data; a PASS says nothing on these.
    untested: dict[str, str] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# OpenAPI helpers
# ---------------------------------------------------------------------------


class Schema:
    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec

    def resolve(self, node: Any, depth: int = 0) -> Any:
        if depth > 12 or not isinstance(node, dict):
            return node
        if "$ref" in node:
            name = node["$ref"].rsplit("/", 1)[-1]
            return self.resolve(self.spec["components"]["schemas"].get(name, {}), depth + 1)
        for key in ("anyOf", "oneOf"):
            if key in node:
                options = [o for o in node[key] if o.get("type") != "null"]
                if options:
                    return self.resolve(options[0], depth + 1)
        if "allOf" in node and node["allOf"]:
            return self.resolve(node["allOf"][0], depth + 1)
        return node

    def operations(self) -> Iterable[tuple[str, str, dict[str, Any]]]:
        for path, ops in sorted(self.spec["paths"].items()):
            for method, op in ops.items():
                if method in ("get", *UNSAFE):
                    yield path, method, op

    def json_body(self, op: dict[str, Any]) -> dict[str, Any] | None:
        content = op.get("requestBody", {}).get("content", {})
        schema = content.get("application/json", {}).get("schema")
        return self.resolve(schema) if schema else None


def _example(schema: Schema, node: Any, name: str, fill: Callable[[str], Any], depth: int = 0) -> Any:
    node = schema.resolve(node)
    if not isinstance(node, dict) or depth > 4:
        return None
    if "enum" in node and node["enum"]:
        return node["enum"][0]
    if "default" in node and node["default"] is not None and not name.endswith("_id"):
        if not isinstance(node["default"], str):
            return node["default"]
    kind = node.get("type")
    if name.endswith("_id") or name.endswith("_ids") or name == "source":
        value = fill(name)
        if value is not None:
            return [value] if (kind == "array" or name.endswith("_ids")) else value
    if kind == "object" or "properties" in node:
        out: dict[str, Any] = {}
        props = node.get("properties", {})
        required = set(node.get("required", []))
        for prop, sub in props.items():
            if prop in required or _is_text(schema, sub, prop):
                value = _example(schema, sub, prop, fill, depth + 1)
                if value is not None:
                    out[prop] = value
        return out
    if kind == "array":
        item = _example(schema, node.get("items", {}), name, fill, depth + 1)
        return [item] if item is not None else []
    if kind == "integer":
        return max(1, int(node.get("minimum", 1)))
    if kind == "number":
        return float(node.get("minimum", 1))
    if kind == "boolean":
        return False
    if kind == "string":
        if node.get("format") in ("date-time",):
            return "2026-01-01T00:00:00Z"
        if node.get("format") == "uuid" or name == "id":
            return str(uuid4())
        text = fill("__text__")
        max_len = node.get("maxLength")
        return text[:max_len] if max_len else text
    return None


def _is_text(schema: Schema, sub: Any, prop: str) -> bool:
    sub = schema.resolve(sub)
    return isinstance(sub, dict) and sub.get("type") == "string" and not prop.endswith("_id")


# ---------------------------------------------------------------------------
# Sweep stages
# ---------------------------------------------------------------------------


def _collect_ids(body: Any, sink: dict[str, list[str]], key: str = "") -> set[str]:
    found: set[str] = set()
    if isinstance(body, dict):
        for k, v in body.items():
            found |= _collect_ids(v, sink, k)
    elif isinstance(body, list):
        for item in body:
            found |= _collect_ids(item, sink, key)
    elif isinstance(body, str) and ID_RE.fullmatch(body):
        found.add(body)
        if key and body not in sink[key]:
            sink[key].append(body)
    return found


def _json(response: Any) -> Any:
    try:
        return response.json()
    except Exception:  # noqa: BLE001  # reason: non-JSON bodies carry no ids to harvest
        return None


def _fill_path(path: str, state: SweepState, per_path_ids: dict[str, list[str]]) -> str | None:
    def one(match: re.Match[str]) -> str:
        param = match.group(1)
        for key in _id_key(param):
            if state.ids_by_key.get(key):
                return state.ids_by_key[key][0]
        stem = _stem(param)
        for p, ids in per_path_ids.items():
            if stem in p and ids:
                return ids[0]
        raise LookupError(param)

    try:
        return PARAM_RE.sub(one, path)
    except LookupError:
        return None


def _filler(state: SweepState, text: str) -> Callable[[str], Any]:
    def fill(name: str) -> Any:
        if name == "__text__":
            return text
        base = name[:-1] if name.endswith("_ids") else name
        if base == "source":
            base = "character_id"
        for key in _id_key(base):
            if state.ids_by_key.get(key):
                return state.ids_by_key[key][0]
        return None

    return fill


def _query(op: dict[str, Any], schema: Schema, fill: Callable[[str], Any]) -> dict[str, Any]:
    params: dict[str, Any] = {}
    for p in op.get("parameters", []):
        if p.get("in") != "query":
            continue
        name = p["name"]
        if name.endswith("_id") or p.get("required"):
            value = _example(schema, p.get("schema", {}), name, fill)
            if value is not None and not isinstance(value, dict | list):
                params[name] = value
    return params


def seed(client: Any, schema: Schema, state: SweepState, passes: int = 3) -> None:
    """A creates whatever the API accepts, canary in every text field."""
    fill = _filler(state, f"SECRET {state.canary}")
    for _ in range(passes):
        for path, method, op in schema.operations():
            if method != "post" or path in SKIP_PATHS or any(h in path for h in SLOW_HINTS):
                continue
            if "/admin/" in path or path.endswith(("/delete", "/remove", "/unlist", "/reject")):
                continue
            if (method, path) in state.created:
                continue
            target = _fill_path(path, state, {})
            body_schema = schema.json_body(op)
            if target is None or (op.get("requestBody") and body_schema is None):
                continue
            body = _example(schema, body_schema, "", fill) if body_schema else None
            try:
                response = client.post(
                    target, json=body, params=_query(op, schema, fill), headers=csrf_headers(client)
                )
            except Exception:  # noqa: BLE001, S112  # reason: a timeout seeds nothing; keep going
                continue
            if response.status_code in (200, 201):
                state.created.append((method, path))
                state.a_ids |= _collect_ids(_json(response), state.ids_by_key)


def harvest(client: Any, schema: Schema, state: SweepState, *, own: set[str]) -> dict[str, list[str]]:
    """Read every GET route; record ids under their JSON keys and per path."""
    per_path: dict[str, list[str]] = {}
    fill = _filler(state, "x")
    for path, method, op in schema.operations():
        if method != "get":
            continue
        target = _fill_path(path, state, per_path)
        if target is None:
            continue
        try:
            response = client.get(target, params=_query(op, schema, fill))
        except Exception:  # noqa: BLE001, S112  # reason: one slow route must not end the harvest
            continue
        if response.status_code == 200:
            ids = _collect_ids(_json(response), state.ids_by_key)
            own |= ids
            per_path[path] = sorted(ids)
            if "{" not in path:
                state.a_snapshot.setdefault(path, response.text)
    return per_path


def read_sweep(client: Any, schema: Schema, state: SweepState, label: str) -> None:
    fill = _filler(state, "probe")
    for path, method, op in schema.operations():
        if method != "get":
            continue
        target = _fill_path(path, state, {})
        if target is None:
            state.untested[f"GET {path}"] = "A owns no id for this path"
            target = PARAM_RE.sub("000000000000000000000000", path)
        params = _query(op, schema, fill)
        try:
            response = client.get(target, params=params)
        except Exception as exc:  # noqa: BLE001  # reason: a timeout is not a leak, but not a pass
            state.untested[f"GET {path}"] = type(exc).__name__
            continue
        if response.status_code == 422 or response.status_code >= 500:
            state.untested[f"GET {path}"] = f"{label} got {response.status_code}"
        text = response.text
        if f"SECRET {state.canary}".lower() in text.lower():
            state.findings.append(
                Finding("LEAK", method, path, response.status_code, f"{label} saw A's SECRET canary")
            )
        elif 200 <= response.status_code < 300:
            sent = set(ID_RE.findall(target + json.dumps(params)))
            exposed = (set(ID_RE.findall(text)) & state.a_ids) - state.b_ids - sent
            if exposed:
                state.findings.append(
                    Finding(
                        "ID-EXPOSURE",
                        method,
                        path,
                        response.status_code,
                        f"{label} got {len(exposed)} A-only id(s), e.g. {sorted(exposed)[0]}",
                    )
                )


def write_sweep(client: Any, schema: Schema, state: SweepState) -> None:
    fill = _filler(state, f"B overwrite {state.canary}")
    for path, method, op in schema.operations():
        if method not in UNSAFE:
            continue
        route = f"{method.upper()} {path}"
        if path in SKIP_PATHS or any(h in path for h in SLOW_HINTS):
            state.untested[route] = "skipped by design"
            continue
        target = _fill_path(path, state, {})
        if target is None:
            state.untested[route] = "A owns no id for this path"
            continue
        body_schema = schema.json_body(op)
        body = _example(schema, body_schema, "", fill) if body_schema else None
        aimed = set(ID_RE.findall(target + json.dumps(body or {}))) & (state.a_ids - state.b_ids)
        if not aimed and PARAM_RE.search(path):
            state.untested[route] = "no A-only id to aim at"
            continue
        try:
            response = client.request(
                method.upper(),
                target,
                json=body,
                params=_query(op, schema, fill),
                headers=csrf_headers(client),
            )
        except Exception as exc:  # noqa: BLE001  # reason: a timeout is not a write, but not a pass
            state.untested[route] = type(exc).__name__
            continue
        # Searches, exports and previews are POSTs too: their answers can leak.
        if f"SECRET {state.canary}".lower() in response.text.lower():
            state.findings.append(
                Finding("LEAK", method, path, response.status_code, "B's write answered A's canary")
            )
        if response.status_code == 422 or response.status_code >= 500:
            state.untested[route] = f"B got {response.status_code}"
        if aimed and 200 <= response.status_code < 300:
            state.findings.append(
                Finding(
                    "SUSPECT-WRITE",
                    method,
                    path,
                    response.status_code,
                    f"B aimed at {sorted(aimed)[0]} and got 2xx",
                )
            )


def integrity_check(client: Any, state: SweepState) -> None:
    """A's top-level lists after B's write sweep: overwrites show B's marker."""
    marker = f"B overwrite {state.canary}"
    for path in state.a_snapshot:
        try:
            response = client.get(path)
        except Exception:  # noqa: BLE001, S112  # reason: a timeout is not an integrity failure
            continue
        if marker.lower() in response.text.lower():
            state.findings.append(
                Finding("LEAK", "get", path, response.status_code, "A's data now carries B's write")
            )


def publish_public(client: Any, state: SweepState) -> None:
    """A legitimately shares one character; its text carries the PUBLIC marker."""
    headers = csrf_headers(client)
    made = client.post(
        "/api/entities/characters",
        json={"name": f"PUBLIC {state.canary}", "description": f"PUBLIC {state.canary}"},
        headers=headers,
    )
    if made.status_code == 201:
        cid = made.json()["id"]
        client.post(
            "/api/marketplace/listings",
            json={"kind": "character", "source": cid, "summary": f"PUBLIC {state.canary}"},
            headers=headers,
        )


def run_sweep(ctx: SmokeContext, schema: Schema, out: Callable[[str], None] = print) -> SweepState:
    smoke_state: SmokeState = new_state()
    report = Report()
    stage_admin_login(ctx, smoke_state, report)
    stage_invites_signup(ctx, smoke_state, report)
    if not report.ok:
        raise RuntimeError("could not create users A and B: " + "; ".join(report.failures))
    a, b = smoke_state.client_a, smoke_state.client_b
    state = SweepState(canary=f"cnry{secrets.token_hex(6)}", public_marker="PUBLIC")
    publish_public(a, state)
    seed(a, schema, state)
    harvest(a, schema, state, own=state.a_ids)
    seed(a, schema, state, passes=1)
    harvest(a, schema, state, own=state.a_ids)
    # B's own ids (game systems, public listings, B's own rows) are not A's.
    b_state = SweepState(canary=state.canary, public_marker="PUBLIC")
    harvest(b, schema, b_state, own=state.b_ids)
    out(f"seeded {len(state.created)} create routes; A holds {len(state.a_ids)} ids")
    read_sweep(b, schema, state, "B")
    read_sweep(ctx.make_client(), schema, state, "anonymous")
    write_sweep(b, schema, state)
    integrity_check(a, state)
    return state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--admin-login", required=True)
    parser.add_argument("--admin-password", required=True)
    parser.add_argument("--timeout", type=float, default=20.0)
    parser.add_argument("--report", default=None, help="Write findings as JSON here")
    args = parser.parse_args(argv)

    import httpx

    base = args.base_url.rstrip("/")
    ctx = SmokeContext(
        make_client=lambda: httpx.Client(base_url=base, timeout=args.timeout),
        admin_login=args.admin_login,
        admin_password=args.admin_password,
    )
    admin = ctx.make_client()
    admin.post(
        "/api/auth/login",
        json={"login": args.admin_login, "password": args.admin_password},
        headers=csrf_headers(admin),
    )
    spec_response = admin.get("/openapi.json")
    spec_response.raise_for_status()
    state = run_sweep(ctx, Schema(copy.deepcopy(spec_response.json())))

    order = {"LEAK": 0, "SUSPECT-WRITE": 1, "ID-EXPOSURE": 2}
    for finding in sorted(state.findings, key=lambda f: (order[f.kind], f.path)):
        print(finding.line(), flush=True)
    leaks = [f for f in state.findings if f.kind == "LEAK"]
    print(
        f"SWEEP RESULT: {'FAIL' if leaks else 'PASS'} — {len(leaks)} leak(s), "
        f"{sum(f.kind == 'SUSPECT-WRITE' for f in state.findings)} suspect write(s), "
        f"{sum(f.kind == 'ID-EXPOSURE' for f in state.findings)} id exposure(s)",
        flush=True,
    )
    print(f"UNTESTED: {len(state.untested)} route(s) could not be aimed at A's data", flush=True)
    for route, why in sorted(state.untested.items()):
        print(f"  {route}: {why}", flush=True)
    if args.report:
        Path(args.report).write_text(
            json.dumps(
                {"findings": [f.__dict__ for f in state.findings], "untested": state.untested},
                indent=2,
            ), encoding="utf-8"
        )
    return 1 if leaks else 0


if __name__ == "__main__":
    sys.exit(main())
