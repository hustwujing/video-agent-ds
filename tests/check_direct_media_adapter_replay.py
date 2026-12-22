"""Replay bounded private probe fixtures through the public adapter API offline."""

import argparse
import asyncio
from itertools import islice
from pathlib import Path
import sys
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_media_probe_evidence import ERRORS, FILES, fixture
from shared.direct_local import run_local
from test_direct_media_adapters import PROMPT, Response, adapter, intents


def _receipt(root, name, limit):
    return fixture(root, name, limit).read_bytes()


async def replay(root: Path, case: str, alias: str):
    route = {"G1": "openai-image", "A1": "ark-image", "A2": "ark-video", "H1": "happywan"}[case[:2]]
    api = adapter(route)
    choices = list(intents(route))
    index = {"G1.2": 1, "G1.3": 2, "G1.4": 3, "G1.5": 4, "A1-T2": 1, "A1-E1": 2}.get(case, 0)
    # Negative cases exercise response classification using a valid stub intent.
    # The live request would be blocked at local validation.
    transport = Mock(send=AsyncMock())
    status = ERRORS[case][1] if case in ERRORS else 200
    transport.send.return_value = Response(status, await run_local(_receipt, root, alias + "/receipt", 24_000_000))
    result = await api.submit(choices[index], transport)
    queries = sorted(islice((root / alias).glob("query*"), 66))
    assert len(queries) <= 65
    for q in queries:
        assert result.accepted and result.state in ("accepted", "pending") and not result.incident
        body = await run_local(_receipt, root, alias + "/" + q.name, 1_000_000)
        transport.send.return_value = Response(200, body)
        result = await api.query(result.accepted, transport, prompt=PROMPT)
    assert transport.send.call_count == transport.send.await_count == 1 + len(queries)
    if case in ERRORS:
        assert result.state == ("failed" if case == "H1-N1" else "rejected")
        assert result.incident.causes[0].code == ERRORS[case][2]
    else:
        assert result.state == "succeeded" and result.artifact
    return len(queries)


async def main(root: Path):
    total = queries = 0
    for case, row in {**FILES, **ERRORS}.items():
        if case == "PVT1":
            continue  # No raw HTTP envelope in this fixture.
        try:
            queries += await replay(root, case, row[0])
        except Exception:
            raise SystemExit(f"failed adapter replay {case}") from None
        total += 1
    print(f"PASS {total} submissions, {queries} queries, no network")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence-root", type=Path, required=True)
    root = parser.parse_args().evidence_root.resolve()
    if not __debug__:
        raise SystemExit("run without -O")
    asyncio.run(main(root))
