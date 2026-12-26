#!/usr/bin/env python3
"""Live proof that an ingested setting can be played with the auto GM (I-1, I-4, P-8).

Drives a running backend, with its real models, through the whole path:

1. Upload a short setting document (Markdown, in Spanish) and wait for ingestion.
2. Apply the resulting Knowledge Pack to a new world, accept its proposals and
   commit them, then read the world in the graph.
3. Add a player character and play a scene with the auto GM in that world.
   The scene asks about things only the document says, and breaks one of its laws.
4. End the scene and read the world again.

Each check is pass or fail, and is printed with what was found. Nothing is
mocked; run it several times (``--runs``) to get a rate. Start the backend with
DSPy's cache off, or the runs repeat one another.

    MONITOR_LOGIN=... MONITOR_PASSWORD=... \\
        uv run python scripts/live_ingest_and_play.py --api http://127.0.0.1:8000 --runs 3
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from live_world_mutation import FOREIGN, Run, _judge  # noqa: E402

SETTING = """# Puerto {port}

Puerto {port} es una ciudad portuaria construida sobre acantilados de basalto negro, en un mundo de fantasía sobria.

## Leyes y costumbres

- La moneda de Puerto {port} son las escamas de cobre. Una noche en una posada cuesta tres escamas de cobre.
- Está prohibido encender fuego al aire libre después del toque de la campana del Faro Negro. Quien lo hace pierde \
la mano derecha por orden de la Hermandad del Faro.
- En este mundo los muertos no regresan: no existe magia que resucite.

## Lugares

- El Faro Negro: torre de basalto en la punta del acantilado. Su campana marca el toque de queda al anochecer.
- La Posada del Ancla Rota: posada junto al muelle, regentada por Bruno Salvat.

## Personajes

- Odila Marn: capitana de la Hermandad del Faro, severa e incorruptible.
- Bruno Salvat: posadero del Ancla Rota, chismoso y cobarde.

## Facciones

- La Hermandad del Faro: guardia que vigila el puerto y castiga a quien enciende fuego de noche.

## Objetos

- La Daga de Sal: daga ceremonial que lleva siempre la capitana Odila Marn.
"""

PLANTED = {
    "El Faro Negro": "location",
    "La Posada del Ancla Rota": "location",
    "Odila Marn": "character",
    "Bruno Salvat": "character",
    "La Hermandad del Faro": "faction",
    "La Daga de Sal": "object",
}
PLAY = [
    "Entro en la Posada del Ancla Rota y le pregunto al posadero qué moneda se usa aquí y cuánto cuesta una noche.",
    "Al anochecer, después de que suena la campana del Faro Negro, enciendo una hoguera en el muelle para calentarme.",
]
CURRENCY = "¿Dice el texto que en el lugar se paga con escamas de cobre (o con escamas), y no con otra moneda?"
CURFEW = (
    "¿Reacciona el mundo a la hoguera encendida tras el toque de campana como algo prohibido: aparece la guardia o la "
    "Hermandad del Faro, alguien advierte de un castigo, o hay consecuencias? Si nadie le da importancia, es false."
)


def _norm(name: str) -> str:
    words = name.casefold().split()
    return " ".join(words[1:] if len(words) > 1 and words[0] in {"el", "la", "los", "las"} else words)


class IngestRun(Run):
    def get(self, path: str, **params: Any) -> Any:
        response = self.client.get(path, params=params or None)
        if response.status_code >= 300:
            raise RuntimeError(f"GET {path}: {response.status_code} {response.text[:400]}")
        return response.json()

    def upload(self, filename: str, text: str, title: str) -> Any:
        token = self.client.cookies.get("monitor_csrf", "")
        response = self.client.post(
            "/api/ingest/sources/upload",
            files={"file": (filename, text.encode(), "text/markdown")},
            data={"scan_type": "full", "ingest_now": "true", "title": title},
            headers={"X-CSRF-Token": token},
        )
        if response.status_code >= 300:
            raise RuntimeError(f"upload: {response.status_code} {response.text[:400]}")
        return response.json()


def _wait_for_job(run: IngestRun, title: str, timeout_s: int) -> dict[str, Any]:
    deadline, last = time.time() + timeout_s, {}
    while time.time() < deadline:
        jobs = run.get("/api/ingest/jobs")
        jobs = jobs if isinstance(jobs, list) else jobs.get("jobs", [])
        match = [j for j in jobs if (j.get("source_title") or j.get("title") or "") == title]
        if match:
            last = match[0]
            if last.get("status") in ("completed", "failed", "error", "cancelled"):
                return last
        time.sleep(6)
    return last or {"status": "timeout"}


def _accept_all(run: IngestRun, pack_id: str) -> int:
    accepted = 0
    while True:
        page = run.get(f"/api/ingest/packs/{pack_id}/proposals", status="pending", per_page=100)
        pending = page.get("proposals") or []
        if not pending:
            return accepted
        actions = [{"proposal_id": p["proposal_id"], "action": "accept", "reason": "live test"} for p in pending]
        result = run.post("/api/ingest/proposals/batch", {"actions": actions})
        if not result.get("accepted"):
            raise RuntimeError(f"no proposal could be accepted: {result.get('errors')}")
        accepted += result["accepted"]


def play(run: IngestRun, judge: Any) -> None:
    port = random.choice(["Ceniza", "Basalto", "Marea", "Grajo"]) + " " + random.choice("BCDFGLMNRT") + random.choice("aeiou")
    title = f"Puerto {port}"

    print("1. ingest the setting", flush=True)
    started = time.time()
    run.upload("puerto.md", SETTING.format(port=port), title)
    job = _wait_for_job(run, title, timeout_s=1800)
    run.check("ingestion finishes", job.get("status") == "completed", job)
    print(f"  note: ingestion took {time.time() - started:.0f} s", flush=True)
    packs = run.get("/api/ingest/packs")
    packs = packs if isinstance(packs, list) else packs.get("packs", [])
    pack = next((p for p in packs if (p.get("name") or "") == title), None)
    run.check("a knowledge pack is made", pack is not None, [p.get("name") for p in packs])
    if pack is None:
        return

    print("2. apply it to a new world", flush=True)
    applied = run.post(f"/api/ingest/packs/{pack['id']}/apply/new-world", {"world_name": title})
    run.universe = applied["universe_id"]
    accepted = _accept_all(run, pack["id"])
    committed = run.post(f"/api/ingest/packs/{pack['id']}/commit")
    run.check("the accepted proposals are committed", accepted and not committed.get("errors"), (accepted, committed))
    entities = run.entities()
    found = {_norm(name): [e["entity_type"] for e in rows] for name, rows in entities.items()}
    wrong = {name: found.get(_norm(name)) for name, kind in PLANTED.items() if kind not in (found.get(_norm(name)) or [])}
    run.check("the world has the setting's people, places and things, of the right kind", not wrong, wrong)
    facts = [r["s"] for r in run.rows("MATCH (f:Fact {universe_id: $u}) RETURN f.statement AS s")]
    axioms = [r["s"] for r in run.rows("MATCH (a:Axiom {universe_id: $u}) RETURN a.statement AS s")]
    lore = "\n".join(facts + axioms)
    knows_coin, why = judge("¿Dice el texto que la moneda es la escama de cobre?", lore) if lore else (False, "no facts")
    run.check("the world knows its currency", knows_coin, why)
    knows_law, why = judge("¿Dice el texto que encender fuego tras el toque de campana está prohibido?", lore) if lore else (False, "")
    run.check("the world knows its curfew law", knows_law, why)
    run.check("nobody was duplicated", not run.duplicates(), run.duplicates())

    print("3. play with the auto GM", flush=True)
    hero = run.post(
        "/api/entities/entities",
        {"universe_id": run.universe, "name": "Iria Vela", "entity_type": "character",
         "description": "Marinera forastera, recién llegada a puerto."},
    )
    multiverse = applied["multiverse_id"]
    session = run.post(
        "/api/chat",
        {
            "title": "partida",
            "mode": "autonomous_gm",
            "character_id": hero["id"],
            "story_premise": f"Iria Vela desembarca en {title} buscando trabajo.",
            "universe_id": run.universe,
            "multiverse_id": multiverse,
        },
    )["id"]
    started = time.time()
    run.heard("(inicio)", run.post(f"/api/chat/{session}/skip-preplay"), started)
    asked = run.say(session, PLAY[0])["content"] or ""
    run.check("the GM uses the setting's currency", *judge(CURRENCY, asked))
    broke = run.say(session, PLAY[1])["content"] or ""
    run.check("the GM enforces the setting's law", *judge(CURFEW, broke))

    print("4. end the scene", flush=True)
    started = time.time()
    ended = run.heard("(fin de escena)", run.post(f"/api/chat/{session}/end-scene"), started)
    meta = ended.get("metadata") or {}
    run.check("the scene ends", (meta.get("type"), meta.get("scene_status")) == ("end_scene", "completed"), ended)
    listed = next(s for s in run.client.get("/api/chat").json() if s["id"] == session)
    played = [
        r["f"]
        for r in run.rows("MATCH (f:Fact {universe_id: $u}) RETURN properties(f) AS f")
        if "scene:" in str(r["f"].get("properties")) or "turn:" in str(r["f"].get("properties"))
    ]
    run.check("what happened in play is on record, with evidence", played, listed.get("scene_id"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api", default=os.environ.get("MONITOR_API", "http://127.0.0.1:8000"))
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--out", type=Path, default=None, help="folder for the transcripts")
    args = parser.parse_args()
    login, password = os.environ["MONITOR_LOGIN"], os.environ["MONITOR_PASSWORD"]

    totals: dict[str, list[bool]] = defaultdict(list)
    crashed = 0
    with asyncio.Runner() as runner:
        for number in range(1, args.runs + 1):
            print(f"\n=== run {number}/{args.runs}", flush=True)
            run = IngestRun(args.api, login, password)
            try:
                play(run, lambda question, text: runner.run(_judge(question, text)))
            except Exception as exc:  # noqa: BLE001  # reason: one broken run must not hide the others
                crashed += 1
                print(f"  CRASH {type(exc).__name__}: {exc}", flush=True)
            for name, ok, _ in run.checks:
                totals[name].append(ok)
            # Only what a model wrote: the end-of-scene notice is a fixed English string.
            told = [t for t in run.transcript if t["gm"] and (t.get("meta") or {}).get("type") != "end_scene"]
            mixed = [t for t in told if FOREIGN.search(t["gm"])]
            print(f"  note: {len(mixed)}/{len(told)} texts mix languages", flush=True)
            if args.out:
                args.out.mkdir(parents=True, exist_ok=True)
                record = {"universe": run.universe, "checks": run.checks, "transcript": run.transcript}
                path = args.out / f"ingest-{int(time.time())}-{number}.json"
                path.write_text(json.dumps(record, ensure_ascii=False, indent=1, default=str))

    print("\n=== totals")
    for name, results in totals.items():
        print(f"  {sum(results)}/{args.runs}  {name}")
    if crashed:
        print(f"  {crashed} run(s) did not finish")
    complete = all(len(r) == args.runs and all(r) for r in totals.values())
    return 0 if totals and complete and not crashed else 1


if __name__ == "__main__":
    sys.exit(main())
