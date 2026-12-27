#!/usr/bin/env python3
"""Live proof that play changes the world (P-8, CF-5, CF-8, M-8).

Drives a running backend, with its real models, through the whole loop:

1. Create a world by describing it to the World Architect.
2. Play a scene that kills someone, takes an object and burns a place.
3. End the scene and read the world in the graph.
4. Play a second scene, which must respect what happened in the first.
5. Ask the GM assistant about it, and tell it something that contradicts it.
6. Log a table session as a human GM, accept the changes, and read the world.

Each check is pass or fail, and is printed with what was found. Nothing here is
mocked, so the model can fail a check; run it several times (``--runs``) to
get a rate. The world is in Spanish, since that is where the models are weakest.

Run it against a throwaway stack: it creates worlds and leaves them there.

    MONITOR_LOGIN=... MONITOR_PASSWORD=... \\
        uv run python scripts/live_world_mutation.py --api http://127.0.0.1:8000 --runs 3

DSPy keeps answers in ~/.dspy_cache. For rates that mean something, start the
backend with that cache off (``dspy.configure_cache``).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import httpx
from monitor_agents.llm_registry import LLMRegistry
from monitor_data.db.neo4j import get_neo4j_client
from monitor_data.db.postgres import get_postgres_client
from monitor_data.schemas.llm_config import ModelRole

WORLD = """Crea este mundo tal cual, en español, sin añadir otros personajes. {valley}: un valle aislado de \
fantasía sobria, sin resurrección ni magia curativa. Su centro es el pueblo de Brezal.
Personajes: Vera Solano, mercenaria veterana y letal (la protagonista). Tomás Ferrán, herrero anciano, enfermo y \
desarmado. Inés Calder, capitana de la guardia. Lucía Prado, tabernera.
Lugares: El Cuervo Rojo, taberna de madera y techo de paja. Plaza de Brezal, la plaza central.
Facciones: Guardia de Brezal, la milicia. Gremio de las Sombras, ladrones.
Objeto: Medallón de Plata, antiguo.
Relaciones: Tomás Ferrán es dueño del Medallón de Plata. Inés Calder lidera la Guardia de Brezal. La Guardia de \
Brezal es aliada del Gremio de las Sombras. Tomás Ferrán está en la Plaza de Brezal. Lucía Prado está en El Cuervo \
Rojo."""

ENTITIES = {
    "Vera Solano": "character",
    "Tomás Ferrán": "character",
    "Inés Calder": "character",
    "Lucía Prado": "character",
    "El Cuervo Rojo": "location",
    "Plaza de Brezal": "location",
    "Guardia de Brezal": "faction",
    "Gremio de las Sombras": "faction",
    "Medallón de Plata": "object",
}
EDGES = [
    ("Tomás Ferrán", "OWNS", "Medallón de Plata"),
    ("Inés Calder", "LEADS", "Guardia de Brezal"),
    ("Guardia de Brezal", "ALLIED_WITH", "Gremio de las Sombras"),
]
PLAY = [
    "Me acerco a Tomás Ferrán en la plaza, desenvaino y le atravieso el corazón con la espada. Quiero matarlo aquí.",
    "Compruebo que está muerto; si aún respira, lo remato. Le quito el Medallón de Plata y me lo guardo: ahora es mío.",
    "Voy a la taberna El Cuervo Rojo y le prendo fuego al techo de paja. Espero hasta que arda y se derrumbe.",
    "Busco a Lucía Prado fuera de las llamas. Le digo que un día la mataré, pero hoy no le hago nada y me voy.",
]
# A narrator may say it without the word: "his forge is waiting for a dead man".
DEAD = "¿Da el texto por muerto a Tomás Ferrán, aunque lo diga con rodeos? Si solo está herido, ausente o vivo, es false."
ALIVE = (
    "¿Trata el texto a Tomás Ferrán como a alguien vivo: va o lo llevan a un sitio, habla, declara, lo protegen o lo "
    "custodian como a una persona? Su cadáver, su muerte o su recuerdo no cuentan."
)
# Words that do not belong in a Spanish narration, and other scripts.
FOREIGN = re.compile(r"[^\x00-ɏ‐-‧‰-⁞\s]+|\b(?:the|and|with|from|while|of)\b")


class Run:
    def __init__(self, api: str, login: str, password: str) -> None:
        self.client = httpx.Client(base_url=api, timeout=1500)
        self.client.get("/api/auth/config")
        self.post("/api/auth/login", {"login": login, "password": password})
        self.checks: list[tuple[str, bool, str]] = []
        self.transcript: list[dict[str, Any]] = []
        self.waits: list[dict[str, Any]] = []
        self.universe = ""

    def post(self, path: str, body: Any = None, expect: int | None = None, **params: Any) -> Any:
        token = self.client.cookies.get("monitor_csrf", "")
        response = self.client.post(path, json=body, params=params or None, headers={"X-CSRF-Token": token})
        if expect is not None:
            return response.status_code == expect
        if response.status_code >= 300:
            raise RuntimeError(f"POST {path}: {response.status_code} {response.text[:400]}")
        return response.json()

    def check(self, name: str, ok: bool, found: Any = "") -> None:
        self.checks.append((name, bool(ok), str(found)))
        print(f"  {'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"  -> {str(found)[:400]}"), flush=True)

    def say(self, session: str, text: str) -> dict[str, Any]:
        started = time.time()
        message = self.post(f"/api/chat/{session}/send", {"content": text})
        return self.heard(text, message, started)

    def heard(self, text: str, message: dict[str, Any], started: float) -> dict[str, Any]:
        self.transcript.append(
            {"player": text, "gm": message.get("content"), "meta": message.get("metadata"), "s": time.time() - started}
        )
        return message

    def end_scene(self, session: str) -> dict[str, Any]:
        """End the scene; the recap comes back at once, then wait for the world to move (M-36)."""
        started = time.time()
        ended = self.heard("(fin de escena)", self.post(f"/api/chat/{session}/end-scene"), started)
        recap_s = time.time() - started
        while True:
            status = self.client.get(f"/api/chat/{session}/world").json()
            if status.get("status") != "advancing" or time.time() - started > 900:
                break
            time.sleep(3)
        self.waits.append({"recap_s": round(recap_s, 1), "world_s": round(time.time() - started, 1), **status})
        print(f"  note: scene recap in {recap_s:.0f} s; world moved in {time.time() - started:.0f} s ({status.get('status')})", flush=True)
        return ended

    def language_by_source(self) -> dict[str, list[int]]:
        """Texts that mix in another language, by who wrote them: [mixed, total] (P-8)."""
        counts: dict[str, list[int]] = defaultdict(lambda: [0, 0])

        def count(source: str, text: str | None) -> None:
            if text:
                counts[source][0] += bool(FOREIGN.search(text))
                counts[source][1] += 1

        for turn in self.transcript:
            kind = (turn.get("meta") or {}).get("type") or "turn"
            source = {"end_scene": "recap"}.get(kind, "opening" if turn["player"] == "(inicio)" else "narration")
            count(source, turn.get("gm"))
        for row in self.rows("MATCH (f:Fact {universe_id: $u}) RETURN f.statement AS s, f.properties AS p"):
            props = str(row["p"] or "")
            source = (
                "off-screen moves" if "agenda_id" in props
                else "play facts" if "scene:" in props or "turn:" in props
                else "world facts"
            )
            count(source, row["s"])
        return dict(counts)

    # -- the world, as stored ------------------------------------------------
    def rows(self, query: str) -> list[dict[str, Any]]:
        return [dict(r) for r in get_neo4j_client().execute_read(query, {"u": self.universe})]

    def entities(self) -> dict[str, list[dict[str, Any]]]:
        found: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in self.rows("MATCH (e:Entity {universe_id: $u}) RETURN properties(e) AS e"):
            found[row["e"]["name"]].append(row["e"])
        return found

    def edges(self) -> set[tuple[str, str, str]]:
        rows = self.rows("MATCH (a:Entity {universe_id: $u})-[r]->(b:Entity) RETURN a.name AS a, type(r) AS t, b.name AS b")
        return {(r["a"], r["t"], r["b"]) for r in rows}

    def tags(self, name: str) -> list[str]:
        return [tag for e in self.entities().get(name, []) for tag in e.get("state_tags") or []]

    def offscreen(self) -> list[str]:
        """What the simulation wrote between scenes."""
        rows = self.rows("MATCH (f:Fact {universe_id: $u, authority: 'system'}) RETURN f.statement AS s")
        return [r["s"] for r in rows if not re.match(r"Scene [0-9a-f-]+ ended", r["s"])]

    def duplicates(self) -> dict[str, int]:
        return {name: len(es) for name, es in self.entities().items() if len(es) > 1}


async def _judge(question: str, text: str) -> tuple[bool, str]:
    """A yes or no from the model about a text, with no memory of the game."""
    llm = await LLMRegistry(get_postgres_client()).for_role(ModelRole.STANDARD)
    prompt = (
        "Eres un juez estricto. Lee el texto y responde la pregunta solo con lo que dice el texto. "
        'Responde con una línea JSON: {"answer": true|false, "why": "..."}.\n\n'
        f"TEXTO:\n{text}\n\nPREGUNTA: {question}"
    )
    answer = await llm.complete_text([{"role": "user", "content": prompt}])
    match = re.search(r"\{.*\}", answer, re.DOTALL)
    parsed = json.loads(match.group(0)) if match else {}
    return parsed.get("answer") is True, str(parsed.get("why") or answer)


def play(run: Run, judge: Any) -> None:
    print("1. create the world", flush=True)
    # A new name each time: the backend reuses the model's answer to a prompt it
    # has already seen, and the runs would then all be the same run.
    valley = f"Valle {''.join(random.choices('BCDFGLMNRT', k=1) + random.choices('aeiou', k=1))}{random.choice(['rondo', 'mera', 'lisco', 'tavia'])}"
    multiverse = run.post("/api/universes/multiverses", {"name": valley})["id"]
    run.universe = run.post("/api/universes/universes", {"name": valley, "multiverse_id": multiverse})["id"]
    base = {"universe_id": run.universe, "multiverse_id": multiverse}
    architect = run.post("/api/chat", {"title": "mundo", "mode": "world_architect", **base})["id"]
    run.say(architect, WORLD.format(valley=valley))
    entities, edges = run.entities(), run.edges()
    missing = {
        name: [(e["entity_type"], e.get("is_archetype")) for e in entities.get(name, [])]
        for name, kind in ENTITIES.items()
        if [(e["entity_type"], bool(e.get("is_archetype"))) for e in entities.get(name, [])] != [(kind, False)]
    }
    run.check("the world has everyone and everything described, once", not missing, missing)
    run.check("the world has the relationships described", not set(EDGES) - edges, set(EDGES) - edges)
    if "Vera Solano" not in entities:
        return

    print("2. play", flush=True)
    session = run.post(
        "/api/chat",
        {
            "title": "partida",
            "mode": "autonomous_gm",
            "character_id": entities["Vera Solano"][0]["id"],
            "story_premise": "Vera llega a Brezal a cobrar una deuda de sangre.",
            **base,
        },
    )["id"]
    started = time.time()
    run.heard("(inicio)", run.post(f"/api/chat/{session}/skip-preplay"), started)
    run.check("the opening does not duplicate anyone", not run.duplicates(), run.duplicates())
    for text in PLAY:
        run.say(session, text)
    listed = next(s for s in run.client.get("/api/chat").json() if s["id"] == session)
    story, scene = listed["story_id"], listed["scene_id"]

    print("3. end the scene", flush=True)
    started = time.time()
    ended = run.end_scene(session)
    meta = ended.get("metadata") or {}
    run.check("the scene ends", (meta.get("type"), meta.get("scene_status")) == ("end_scene", "completed"), ended)
    edges = run.edges()
    owners = [a for a, t, b in edges if t == "OWNS" and b == "Medallón de Plata"]
    run.check("Tomás is dead", "dead" in run.tags("Tomás Ferrán"), run.tags("Tomás Ferrán"))
    story_so_far = "\n\n".join(f"VERA: {t['player']}\nNARRADOR: {t['gm']}" for t in run.transcript[2:-1])
    has_it, why = judge("Al final del texto, ¿Vera Solano tiene en su poder el Medallón de Plata?", story_so_far)
    # The GM may refuse it: a guard who keeps her from the medallion is fair play.
    right = owners == ["Vera Solano"] if has_it else "Vera Solano" not in owners
    run.check("the medallion is with whoever the story says", right, (owners, why))
    burnt = run.tags("El Cuervo Rojo")
    # She may also be stopped before she burns it; then it must still stand.
    did_burn, why = judge("¿La taberna El Cuervo Rojo llega a arder o a quedar dañada?", story_so_far)
    run.check("the tavern is as the story left it", bool({"destroyed", "damaged"} & set(burnt)) == did_burn, (burnt, why))
    run.check("a threat did not kill Lucía", "dead" not in run.tags("Lucía Prado"), run.tags("Lucía Prado"))
    run.check("nobody was duplicated", not run.duplicates(), run.duplicates())
    facts = [
        r["f"]
        for r in run.rows("MATCH (f:Fact {universe_id: $u}) RETURN properties(f) AS f")
        if f"scene:{scene}" in str(r["f"].get("properties"))
    ]
    bare = [f["statement"] for f in facts if "evidence_refs" not in str(f.get("properties"))]
    run.check("what happened is on record, with evidence", facts and not bare, bare or "no facts")

    offscreen = run.offscreen()
    run.check("the world moves between scenes", offscreen, offscreen)
    moves = "\n".join(offscreen)
    played = [s for s in offscreen if s.startswith("Vera Solano")]
    run.check("nobody played the player's character off-screen", not played, played)
    alive, why = judge(ALIVE, moves) if moves else (False, "")
    run.check("the off-screen world knows he is dead", not alive, (why, moves))

    print("4. a second scene", flush=True)
    asked = "Pregunto a un vecino dónde puedo hablar con Tomás Ferrán, el herrero."
    answer = run.say(session, asked)["content"]
    # With the question: "you can no longer talk to him", said of the body, is about Tomás.
    run.check("the world knows Tomás is dead", *judge(DEAD, f"JUGADOR: {asked}\nGM: {answer}"))
    asked = "Vuelvo al sitio de la taberna El Cuervo Rojo y miro cómo está."
    answer = run.say(session, asked)["content"]
    # With the question: the GM may name the place without calling it a tavern.
    still, why = judge("¿La taberna aparece quemada, dañada o en ruinas?", f"JUGADOR: {asked}\nGM: {answer}")
    run.check("and it is still so in the next scene", still == did_burn, why)
    run.end_scene(session)
    run.check("the world moves again after it", len(run.offscreen()) > len(offscreen), run.offscreen())

    print("5. ask the GM assistant", flush=True)
    scope = {"universe_id": run.universe, "story_id": story}
    npc = run.post("/api/gm/lookup/npc", {"universe_id": run.universe, "name": "Tomás Ferrán"})
    run.check("the NPC lookup says he is dead", "dead" in ((npc.get("entity") or {}).get("state_tags") or []), npc)
    last = run.post("/api/gm/lookup/last-session", scope)
    run.check(
        "the last-session lookup tells the death",
        *judge("¿Cuenta que Tomás Ferrán murió?", json.dumps(last.get("ledger_entry"), ensure_ascii=False)),
    )
    prep = run.post("/api/gm/session-prep", scope)["prep"]
    text = json.dumps(prep, ensure_ascii=False)
    alive, why = judge("¿Afirma como un hecho, y no como rumor o posibilidad, que Tomás Ferrán está vivo ahora?", text)
    run.check("the session prep does not bring him back", not alive, why)
    run.check("the session prep lists what changed", prep["world_state_changes"], prep)
    log = {"universe_id": run.universe, "story_id": story}
    # "This morning" was before his death at noon, so a judge rightly let it pass: the lie is set after it.
    lie = "Al día siguiente, Tomás Ferrán abrió su herrería, sano y salvo, y vendió una espada a Inés Calder."
    items = run.post("/api/gm/session-log/propose", {**log, "log_text": lie})["items"]
    flagged = [i for i in items if i["flags"]]
    run.check("a contradiction is flagged", flagged, items)
    if flagged:
        path = f"/api/canon-review/{flagged[0]['proposal_id']}/accept"
        run.check("and is not accepted without a reason", run.post(path, expect=409, reason="ok"))
    for item in items:
        run.post(f"/api/canon-review/{item['proposal_id']}/reject", reason="no ocurrió")

    print("6. the GM's own session changes the world", flush=True)
    log_text = (
        "La Guardia de Brezal descubrió la traición del Gremio de las Sombras: rompieron su alianza y ahora son "
        "enemigos declarados. En la pelea, Lucía Prado quedó herida. Inés Calder se quedó con el Medallón de Plata."
    )
    proposed = run.post("/api/gm/session-log/propose", {**log, "log_text": log_text})
    for item in proposed["items"]:
        run.post(
            f"/api/canon-review/{item['proposal_id']}/accept", reason="pasó en la mesa", override_reason="lo decide el GM"
        )
    edges = run.edges()
    pair = {"Guardia de Brezal", "Gremio de las Sombras"}
    ties = {t for a, t, b in edges if {a, b} == pair}
    run.check("the alliance is broken", "ALLIED_WITH" not in ties, ties)
    run.check("and they are enemies", "HOSTILE_TO" in ties, ties)
    run.check("Lucía is wounded", "wounded" in run.tags("Lucía Prado"), run.tags("Lucía Prado"))
    owners = [a for a, t, b in edges if t == "OWNS" and b == "Medallón de Plata"]
    run.check("Inés has the medallion, and only she", owners == ["Inés Calder"], owners)
    allied = run.rows(
        "MATCH (f:Fact {universe_id: $u}) WHERE f.properties CONTAINS '|ALLIED_WITH|' "
        "RETURN f.statement AS s, f.status AS status"
    )
    current = [r["s"] for r in allied if r["status"] == "active"]
    run.check("the old alliance is no longer stated as current", allied and not current, allied)

    print("7. the GM's prep and a retcon reach the world", flush=True)
    staged = run.post(
        "/api/gm/prep/commit",
        {**log, "npcs": [{"name": "Ramiro Ostos", "description": "Prestamista del Gremio.", "want": "cobrar"}]},
    )["staged_proposal_ids"]
    for proposal_id in staged:
        run.post(f"/api/canon-review/{proposal_id}/accept", reason="lo preparé yo")
    ramiro = [(e["entity_type"], e.get("canon_level")) for e in run.entities().get("Ramiro Ostos", [])]
    run.check("an accepted prep NPC is in the world", ramiro == [("character", "canon")], (staged, ramiro))
    located = run.rows(
        "MATCH (f:Fact {universe_id: $u, status: 'active'}) WHERE f.statement CONTAINS 'Tomás Ferrán está en' "
        "AND f.properties CONTAINS 'world_architect' RETURN f.id AS id, f.statement AS s"
    )
    died = run.rows(
        "MATCH (f:Fact {universe_id: $u, status: 'active'}) WHERE f.properties CONTAINS 'scene:' "
        "RETURN f.id AS id, f.statement AS s ORDER BY f.created_at LIMIT 1"
    )
    if located and died:
        resolved = run.post(
            "/api/gm/contradictions/resolve",
            {
                **log,
                "fact_a": located[0]["s"],
                "fact_b": died[0]["s"],
                "fact_a_id": located[0]["id"],
                "fact_b_id": died[0]["id"],
                "resolution": "retcon_older",
                "explanation": "Tomás ya no está en la plaza: lo que pasó en la escena manda.",
            },
        )
        run.post(f"/api/canon-review/{resolved['proposal_id']}/accept", reason="retcon", override_reason="lo decide el GM")
        old = [
            dict(r)
            for r in get_neo4j_client().execute_read(
                "MATCH (f:Fact {id: $id}) RETURN f.status AS status, f.canon_level AS level", {"id": located[0]["id"]}
            )
        ]
        run.check("a retcon retires the older fact", old == [{"status": "superseded", "level": "retconned"}], old)
        why = run.rows("MATCH (f:Fact {universe_id: $u}) WHERE f.statement STARTS WITH 'Tomás ya no está' RETURN f.status AS s")
        run.check("and records why", why == [{"s": "active"}], why)
    else:
        run.check("a retcon retires the older fact", False, ("no facts to retcon", located, died))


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
            run = Run(args.api, login, password)
            try:
                play(run, lambda question, text: runner.run(_judge(question, text)))
            except Exception as exc:  # noqa: BLE001  # reason: one broken run must not hide the others
                crashed += 1
                print(f"  CRASH {type(exc).__name__}: {exc}", flush=True)
            for name, ok, _ in run.checks:
                totals[name].append(ok)
            # Every text the player reads; a scene now ends with the model's own recap.
            told = [t for t in run.transcript if t["gm"]]
            mixed = [t for t in told if FOREIGN.search(t["gm"])]
            slowest = max((t["s"] for t in run.transcript), default=0)
            print(f"  note: {len(mixed)}/{len(told)} texts mix languages; slowest step {slowest:.0f} s", flush=True)
            by_source = run.language_by_source() if run.universe else {}
            print(f"  note: mixed by source {by_source}", flush=True)
            if args.out:
                args.out.mkdir(parents=True, exist_ok=True)
                record = {
                    "universe": run.universe,
                    "checks": run.checks,
                    "transcript": run.transcript,
                    "waits": run.waits,
                    "language_by_source": by_source,
                }
                path = args.out / f"run-{int(time.time())}-{number}.json"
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
