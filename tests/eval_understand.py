"""Score how well वाणी detects and understands questions, on lines from real calls.

  python tests/eval_understand.py            # new brain only
  python tests/eval_understand.py --old DIR  # also score an older copy of app/ (e.g. a backup) for comparison

A case passes when: the decision to show a question card matches "show", and (when shown) the clarified
question contains one word from every group in "must". Also checks the speech-to-text junk filter.
"""
import argparse
import importlib
import json
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app import llm, server  # noqa: E402
from app.config import INTERNAL_CLIENT, get_client  # noqa: E402
from app.google_data import load_snapshot  # noqa: E402

CASES = json.loads((ROOT / "tests" / "understand_cases.json").read_text(encoding="utf-8"))

JUNK = ["The", "Settlers.", "Sqlal.blogspot.com.au", "Croni, Croni, Croni, Croni,", "Cnc, Cnc, Cnc, Cnc, Cnc, Cnc, Cnc,",
        "Sleek, Sleek, Sleek,", "Speakers may mix Hindi and English incarcerate, traffic kyun gira, last quarter, branded, non-branded.",
        "Smeakers may mix Hindi and Englishiovascular.", "Thank you for watching.", "Cronology, Cronology,"]
KEEP = ["Website migration", "Top 3", "Yes sir, majorly trend ka bhi ho sakta hai but ek bar audit poori chal raha hai.",
        "What are the top keywords where the non-branded clicks has been improved?", "In the last quarter, branded, non-branded.",
        "Technically, what has changed?"]


def context(client: str) -> tuple[str, str]:
    """(brief, vocab) the way the server builds them for this client."""
    if client == INTERNAL_CLIENT:
        names = [c["name"] for c in server.real_clients()]
        brief = server.INTERNAL_NOTE.format(names=", ".join(names))
        vocab = "Clients: " + ", ".join(names)
        return brief, vocab
    c, snap = get_client(client), load_snapshot(client)
    return "", (server.client_vocab(client, c, snap) if c and snap else "")


def shown(u: dict, new: bool, client: str = "") -> bool:
    if not u.get("is_question"):
        return False
    if not new:
        return True  # the old brain showed every question
    ours = u.get("asked_by") == "us" and client != INTERNAL_CLIENT  # same rule as server.decide
    return not ours and u.get("answerable") != "none"


def run(understand, new: bool, label: str, pause: float = 0.0, models=None):
    ok, times, rows = 0, [], []
    for i, c in enumerate(CASES):
        if i and pause:
            time.sleep(pause)  # stay under the free-tier tokens-per-minute limit
        brief, vocab = context(c["client"])
        t = time.perf_counter()
        try:
            u = understand(c["utter"], brief, "", "", "", vocab, models=models) if new else understand(c["utter"], brief, "", "", "")
        except Exception as e:  # noqa: BLE001
            u = {"is_question": False, "standalone": f"ERROR {e}"}
        times.append(time.perf_counter() - t)
        show = shown(u, new, c["client"])
        good = show == c["show"]
        if good and show:
            s = u.get("standalone", "").lower()
            good = all(any(w in s for w in grp) for grp in c.get("must", []))
        ok += good
        rows.append((good, c["id"], show, u))
        print(f"  {i + 1}/{len(CASES)} {c['id']}: {'ok' if good else 'MISS'} ({u.get('model', '')})", flush=True)
    print(f"\n===== {label}: {ok}/{len(CASES)} correct ({ok / len(CASES):.0%}) · avg {statistics.mean(times):.2f}s "
          f"· max {max(times):.2f}s")
    for good, cid, show, u in rows:
        extra = f" [{u.get('asked_by')}/{u.get('answerable')}/{u.get('confidence')}]" if new else ""
        print(f"  {'OK ' if good else 'XX '} {cid:28} show={show!s:5}{extra}  -> {u.get('standalone', '')[:110]}")
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--old", help="folder containing an older app/ package to compare")
    ap.add_argument("--pause", type=float, default=0.0, help="seconds to wait between cases")
    ap.add_argument("--models", help="comma-separated model ids to score one by one (default: the live chain)")
    a = ap.parse_args()
    junk_ok = sum(not llm.clean_transcript({"text": j}) for j in JUNK)
    keep_ok = sum(bool(llm.clean_transcript({"text": k})) for k in KEEP)
    print(f"STT junk filter: dropped {junk_ok}/{len(JUNK)} junk lines, kept {keep_ok}/{len(KEEP)} real lines")
    for k in KEEP:
        if not llm.clean_transcript({"text": k}):
            print("   wrongly dropped:", k)
    for j in JUNK:
        if llm.clean_transcript({"text": j}):
            print("   junk kept:", j, "->", llm.clean_transcript({"text": j}))
    if a.old:
        tmp = Path(tempfile.mkdtemp()) / "oldapp"
        shutil.copytree(Path(a.old) / "app", tmp)
        sys.path.insert(0, str(tmp.parent))
        old_llm = importlib.import_module("oldapp.llm")
        run(old_llm.understand, False, "OLD brain (gpt-oss-20b, no vocabulary)", a.pause)
    if a.models:
        for m in a.models.split(","):
            run(llm.understand, True, f"NEW brain on {m} only", a.pause, [m.strip()])
    else:
        run(llm.understand, True, "NEW brain (live model chain + vocabulary + who/answerable/confidence)", a.pause)


if __name__ == "__main__":
    main()
