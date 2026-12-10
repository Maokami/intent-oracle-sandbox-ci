#!/usr/bin/env python3
"""Combine base and head isolated candidate witness runs into cand_result_<id>.json.
Runs on the host; treats container stdout strictly as untrusted data."""
import argparse
import json
import os


def load(path, default=None):
    try:
        with open(path) as fh:
            return json.load(fh)
    except Exception:
        return default


def classify_pair(bc, hc, bb, hb):
    if not (bb and hb):
        return False, "build_failed", None
    if bc is None or hc is None:
        return False, "missing_result", None
    bo = bc.get("outcome")
    ho = hc.get("outcome")
    kind = bc.get("kind") or hc.get("kind")
    if bo == "empty_witness" or ho == "empty_witness":
        return False, "empty_witness", None
    if bo == "adapter_mismatch" or ho == "adapter_mismatch":
        return False, "adapter_mismatch", None
    if bo == "timeout" or ho == "timeout":
        return False, "timeout", None
    if bo == "flaky" or ho == "flaky":
        return False, "flaky", None
    if bo == "vacuous":
        return False, "vacuous", None
    if bo in ("compile_error", "collect_error"):
        return False, "base_compile_error", None
    if bo != "pass":
        return False, "base_failed", None

    # base PASS confirmed (deterministic 2/2 runs)!
    if ho == "fail":
        return True, "verified_regression", "runtime_fail"
    if ho == "collect_error":
        # Python import/collection broke on head while passing on base
        return True, "verified_regression", "head_collect_break"
    if ho == "compile_error" and kind in ("cpp", "c", "pybind11_ext"):
        # Valid C++ caller compiled & passed on base, fails to compile on head
        return True, "verified_regression", "head_compile_break"
    if ho == "pass":
        return False, "head_passed", None
    return False, f"other_{ho}", None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--id", required=True)
    ap.add_argument("--prep", required=True)
    ap.add_argument("--runs", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--run-url", default="")
    a = ap.parse_args()

    prep = load(os.path.join(a.prep, "prep.json"), {})
    plan = load(os.path.join(a.prep, "plan.json"), {})
    revs = {}
    for rev in ("base", "head"):
        raw = load(os.path.join(a.runs, f"raw_{rev}.json"))
        run = load(os.path.join(a.runs, f"run_{rev}.json"), {})
        insp = load(os.path.join(a.runs, f"inspect_{rev}.json"), {})
        if not isinstance(raw, dict):
            raw = {"runner_error": "missing or unparsable container output"}
        revs[rev] = dict(container=run, hostconfig=insp.get("HostConfig"), runner=raw)

    bb = revs["base"]["runner"].get("build_ok")
    hb = revs["head"]["runner"].get("build_ok")
    base_map = {c["cid"]: c for c in (revs["base"]["runner"].get("candidates") or [])}
    head_map = {c["cid"]: c for c in (revs["head"]["runner"].get("candidates") or [])}
    all_cids = list(dict.fromkeys(list(base_map.keys()) + list(head_map.keys())))

    evaluated = []
    for cid in all_cids:
        bc = base_map.get(cid)
        hc = head_map.get(cid)
        disc, status, dkind = classify_pair(bc, hc, bb, hb)
        evaluated.append(dict(
            cid=cid,
            kind=(bc or hc or {}).get("kind"),
            discriminating=disc,
            status=status,
            discrimination_kind=dkind,
            base_outcome=(bc or {}).get("outcome"),
            head_outcome=(hc or {}).get("outcome"),
            base_tail=((bc or {}).get("tail") or ((bc or {}).get("runs") or [{}])[0].get("tail") or "")[:400],
            head_tail=((hc or {}).get("tail") or ((hc or {}).get("runs") or [{}])[0].get("tail") or "")[:400],
        ))

    result = dict(
        schema="candidate_replay_result/1",
        id=a.id,
        repo=plan.get("repo"),
        language=plan.get("language"),
        revisions=plan.get("revisions"),
        run_url=a.run_url,
        base_build_ok=bb,
        head_build_ok=hb,
        isolation=dict(
            base=revs["base"]["runner"].get("isolation"),
            head=revs["head"]["runner"].get("isolation"),
        ),
        seconds=dict(
            base=revs["base"]["container"].get("wall_seconds"),
            head=revs["head"]["container"].get("wall_seconds"),
        ),
        candidates=evaluated,
        build_steps=dict(
            base=revs["base"]["runner"].get("build_steps"),
            head=revs["head"]["runner"].get("build_steps"),
        ),
    )

    os.makedirs(a.out, exist_ok=True)
    path = os.path.join(a.out, f"cand_result_{a.id}.json")
    with open(path, "w") as fh:
        json.dump(result, fh, indent=1, sort_keys=True)
    print(json.dumps(dict(id=a.id, base_build_ok=bb, head_build_ok=hb, n=len(evaluated), verified=sum(1 for x in evaluated if x["discriminating"]))))


if __name__ == "__main__":
    main()
