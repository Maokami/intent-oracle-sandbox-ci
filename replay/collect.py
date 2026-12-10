#!/usr/bin/env python3
"""Combine the two isolated revision outputs into result_<id>.json (<= 64 KiB).
Runs on the host; treats container output strictly as untrusted data."""
import argparse
import json
import os

STATUSES = ("verified_regression", "verified_clean_buildable", "needs_manual_witness", "build_failed",
            "timeout", "existing_tests_failed")


def load(path, default=None):
    try:
        with open(path) as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return default


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--id", required=True)
    ap.add_argument("--prep", required=True)
    ap.add_argument("--runs", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--run-url", default="")
    a = ap.parse_args()
    entry = next(p for p in load(a.manifest)["prs"] if p["id"] == a.id)
    prep = load(os.path.join(a.prep, "prep.json"), {})
    revs = {}
    for rev in ("base", "head"):
        raw = load(os.path.join(a.runs, f"raw_{rev}.json"))
        run = load(os.path.join(a.runs, f"run_{rev}.json"), {})
        insp = load(os.path.join(a.runs, f"inspect_{rev}.json"), {})
        if not isinstance(raw, dict):
            raw = {"runner_error": "missing or unparsable container output"}
        revs[rev] = dict(container=run, hostconfig=insp.get("HostConfig"), runner=raw)

    def r(rev):
        return revs[rev]["runner"]

    def ex(rev):
        e = r(rev).get("existing") or {}
        return e.get("ok")

    wall_to = any(revs[x]["container"].get("wall_timeout") for x in revs)
    step_to = any(s.get("rc") == "timeout" and s.get("name") in ("build", "install-project", "configure")
                  for x in revs for s in r(x).get("steps", []))
    bb, hb = r("base").get("build_ok"), r("head").get("build_ok")
    wb = (r("base").get("witness") or {})
    wh = (r("head").get("witness") or {})
    w_base_pass = bool(wb.get("applicable") and wb.get("passed"))
    w_head_fail = bool(wh.get("applicable") and wh.get("failed"))
    # Per-test discrimination: witness tests that pass on base AND fail on head.
    disc = sorted(set(wb.get("passed_ids") or []) & set(wh.get("failed_ids") or []))
    per_test = bool(wb.get("passed_ids") or wb.get("failed_ids") or wh.get("passed_ids") or wh.get("failed_ids"))
    w_crit = "per_test" if per_test else "aggregate"
    eb, eh = r("base").get("existing") or {}, r("head").get("existing") or {}
    base_failed = set(eb.get("failed_ids") or [])
    head_failed = set(eh.get("failed_ids") or [])
    new_fail = sorted(head_failed - base_failed)
    truncated = bool(eb.get("failed_ids_total", 0) > len(eb.get("failed_ids") or [])
                     or eh.get("failed_ids_total", 0) > len(eh.get("failed_ids") or []))
    clean_criterion = None
    if wall_to or step_to:
        status, reason = "timeout", "wall or build-step timeout"
    elif not (bb and hb):
        status, reason = "build_failed", f"base_build_ok={bb} head_build_ok={hb}"
    elif entry["candidate_role"] == "regression":
        if (per_test and disc) or (not per_test and w_base_pass and w_head_fail):
            status = "verified_regression"
            reason = (f"{len(disc)} followup witness test(s) pass on base and fail on head" if per_test
                      else "followup witness script passes on base and fails on head")
        else:
            why = prep.get("witness", {}).get("reason") or wb.get("note") or wh.get("note") or ""
            status = "needs_manual_witness"
            reason = f"witness_base_pass={w_base_pass} witness_head_fail={w_head_fail} {why}".strip()
    else:
        if eb.get("ok") and eh.get("ok"):
            status, reason, clean_criterion = "verified_clean_buildable", "both revisions build; related tests green", "all_green"
        elif (eh.get("tests") or 0) > 0 and not new_fail and not truncated and eh.get("rc") not in (None, "timeout", 2, 3, 4, 5):
            status, reason = "verified_clean_buildable", "both build; head adds no failing test beyond base failures"
            clean_criterion = "no_new_failures_vs_base"
        else:
            status, reason = "existing_tests_failed", f"base_ok={eb.get('ok')} head_ok={eh.get('ok')} new_failures={new_fail[:10]}"
    summary = dict(base_build_ok=bb, head_build_ok=hb, base_existing_tests_ok=ex("base"),
                   head_existing_tests_ok=ex("head"), head_new_failures_vs_base=new_fail[:30],
                   witness_applicable=bool(wb.get("applicable") or wh.get("applicable")),
                   witness_base_pass=w_base_pass, witness_head_fail=w_head_fail,
                   witness_criterion=w_crit, witness_discriminating_tests=disc[:30],
                   status=status, status_reason=reason[:500], clean_criterion=clean_criterion,
                   seconds=dict(base=revs["base"]["container"].get("wall_seconds"),
                                head=revs["head"]["container"].get("wall_seconds")))
    assert status in STATUSES
    result = dict(schema="replay_result/1", id=entry["id"], repo=entry["repo"], pr_number=entry["pr_number"],
                  split=entry["split"], language=entry["language"], candidate_role=entry["candidate_role"],
                  manifest_base_sha=entry["base_sha"], replay_base_sha=prep.get("merge_base"),
                  head_sha=entry["head_sha"], run_url=a.run_url, prep=prep, summary=summary, revisions=revs)
    out = json.dumps(result, indent=1, sort_keys=True)
    # Enforce the 64 KiB result budget: drop step tails first, then id lists.
    while len(out.encode()) > 65536:
        shrunk = False
        for rev in revs.values():
            for s in rev["runner"].get("steps", []):
                if s.get("tail") and len(s["tail"]) > 100:
                    s["tail"] = s["tail"][-len(s["tail"]) // 2:]
                    shrunk = True
        if not shrunk:
            for rev in revs.values():
                for k in ("existing", "witness"):
                    d = rev["runner"].get(k) or {}
                    if d.get("passed_ids"):
                        d["passed_ids"] = d["passed_ids"][: len(d["passed_ids"]) // 2]
                        shrunk = True
        if not shrunk:
            result["prep"] = {k: prep.get(k) for k in ("checks", "merge_base", "witness")}
            out = json.dumps(result, sort_keys=True)
            break
        out = json.dumps(result, indent=1, sort_keys=True)
    os.makedirs(a.out, exist_ok=True)
    path = os.path.join(a.out, f"result_{entry['id']}.json")
    with open(path, "w") as fh:
        fh.write(out)
    assert os.path.getsize(path) <= 65536, "result exceeds 64 KiB"
    print(json.dumps(dict(id=entry["id"], **summary)))


if __name__ == "__main__":
    main()
