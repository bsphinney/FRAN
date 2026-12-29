"""requeue_parked.py — mark parked corpus-run sets for the per-run mass accuracy route.

A set is parked by corpus_diann_drip.py after three failed attempts. This reads each parked set's
step-1b evidence (output/search/window.json) and marks the ones that stopped because the probed
runs disagree -- on mass accuracy or on the scan-window radius -- or because only one probed
run gave a mass accuracy at all, with route_next = per-run-massacc.
`corpus_diann_drip.py --per-run --submit` then searches those as one DIA-NN job each, with
--individual-mass-acc and --individual-windows.

Sets parked for any other reason are listed and left alone: a different cause needs its own fix,
and re-queuing it blind would only fail three more times.

    python requeue_parked.py            # report only
    python requeue_parked.py --apply    # write route_next into state.json

Run --apply under the drip's lock, on the node that runs the cron, so a firing cannot write the
state file at the same moment:
    flock /tmp/fran_corpus_drip.lock python requeue_parked.py --apply
"""
import argparse
import collections
import json
import os

import corpus_diann_drip as d


def evidence(name):
    """(eligible, reason) from one set's window.json."""
    path = os.path.join(d.OUT_ROOT, name, "output", "search", "window.json")
    try:
        with open(path) as fh:
            w = json.load(fh)
    except (OSError, ValueError) as e:
        return False, "no readable window.json (%s)" % type(e).__name__
    refused = w.get("mass_acc_refused") or []
    if any("disagree" in r for r in refused):
        return True, "probes disagree on mass accuracy"
    if any("only 1 run logged" in r for r in refused):
        # A two- or three-run set where one probe gave no tolerance: there is no median to pin,
        # which is the same dead end, and per-run measurement does not need one.
        return True, "only one probed run gave a mass accuracy, so there is no median to pin"
    if refused:
        return False, "mass accuracy refused for another reason: %s" % refused[0][:90]
    probes = [p for p in (w.get("probes") or []) if p.get("radius")]
    if w.get("window_radius") is None and len(probes) >= 2 and w.get("radii_agree") is False:
        return True, "probes disagree on the scan-window radius"
    if w.get("failed"):
        return False, "a probe failed outright"
    return False, "step 1b evidence shows no disagreement (stopped_because=%s)" % w.get("stopped_because")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    st = d.load_state()
    why = collections.Counter()
    runs = collections.Counter()
    marked = 0
    for sk, v in st.items():
        if not isinstance(v, dict) or v.get("status") != "parked":
            continue
        if v.get("route_next") == d.PER_RUN:
            why["already marked"] += 1
            continue
        ok, reason = evidence(v.get("name") or "")
        why[("MARK  " if ok else "leave ") + reason] += 1
        runs[("MARK  " if ok else "leave ") + reason] += int(v.get("n_runs") or 0)
        if ok:
            marked += 1
            if a.apply:
                v["route_next"] = d.PER_RUN
                v["requeued_because"] = reason
    for k, n in why.most_common():
        print("%4d sets %5d runs  %s" % (n, runs[k], k))
    if a.apply and marked:
        d.save_state(st)
    print("%s %d set(s) for the per-run route" % ("marked" if a.apply else "would mark", marked))


if __name__ == "__main__":
    main()
