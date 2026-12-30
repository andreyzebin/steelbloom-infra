"""Compare chat admission policies offline using a Steelbloom worker journal."""

import argparse
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
import json
import math
import statistics
import sys

from model_api import CHAT_WAIT, choose_chat


@dataclass(frozen=True)
class Request:
    id: str
    model: str
    accepted_at: float
    admitted_after_s: float
    serving_after_s: float
    elapsed_s: float


def read_trace(lines):
    requests = []
    switch_times = defaultdict(list)
    excluded = 0
    for line in lines:
        if line.startswith("chat_request "):
            event = json.loads(line.removeprefix("chat_request "))
            status = event["status"]
            admitted = event["admitted_after_s"]
            serving = event["serving_after_s"]
            elapsed = event["elapsed_s"]
            if (event["outcome"] != "response" or status is None or not 200 <= status < 300
                    or admitted is None or serving is None):
                excluded += 1
                continue
            if not 0 <= admitted <= serving <= elapsed:
                raise ValueError(f"Invalid phase times for {event['request_id']}")
            requests.append(Request(event["request_id"], event["model"], event["accepted_at"],
                                    admitted, serving, elapsed))
        elif line.startswith("chat_switch "):
            fields = dict(item.split("=", 1) for item in line.split()[1:])
            if fields["from"] != fields["to"]:
                switch_times[fields["from"], fields["to"]].append(float(fields["total_s"]))
    requests.sort(key=lambda request: request.accepted_at)
    if not requests:
        raise ValueError("No completed chat requests in the trace.")
    if len({request.id for request in requests}) != len(requests):
        raise ValueError("Duplicate chat request IDs in the trace.")
    return requests, switch_times, excluded


def simulate(requests, initial_model, switch_times, *, rounds, prefer_loaded=True, wait_seconds=CHAT_WAIT):
    arrivals = deque(requests)
    pending = {}
    current_round = {}
    selected = initial_model
    started_at = arrivals[0].accepted_at
    now = started_at
    waits = []
    ready_waits = []
    model_waits = defaultdict(list)
    expired = Counter()
    total_switch_s = 0
    total_service_s = 0
    switches = 0
    while arrivals or current_round or pending:
        if not current_round and not pending:
            now = max(now, arrivals[0].accepted_at)
        while arrivals and arrivals[0].accepted_at <= now:
            request = arrivals.popleft()
            pending[request.id] = request
        for queue in (current_round, pending):
            stale = [key for key, request in queue.items()
                     if (now - request.accepted_at >= wait_seconds if wait_seconds
                         else now > request.accepted_at)]
            for key in stale:
                expired[queue.pop(key).model] += 1
        if not current_round and not pending:
            continue
        if rounds:
            if not current_round:
                current_round, pending = pending, {}
            preferred = selected if prefer_loaded else next(iter(current_round.values())).model
            winner = choose_chat({key: value.model for key, value in current_round.items()}, preferred)
            request = current_round.pop(winner)
        else:
            request = pending.pop(next(iter(pending)))
        wait = now - request.accepted_at
        waits.append(wait)
        if request.model != selected:
            pair = selected, request.model
            if not switch_times.get(pair):
                raise ValueError(f"No measured switch time for {selected} -> {request.model}")
            duration = statistics.median(switch_times[pair])
            total_switch_s += duration
            switches += 1
            now += duration
            selected = request.model
        ready_wait = now - request.accepted_at
        ready_waits.append(ready_wait)
        model_waits[request.model].append((wait, ready_wait))
        service_time = request.elapsed_s - request.serving_after_s
        total_service_s += service_time
        now += service_time
    profiles = {}
    for model in sorted(model_waits.keys() | expired.keys()):
        measurements = model_waits[model]
        profiles[model] = {
            "served": len(measurements), "expired": expired[model],
            "max_admission_wait_seconds": round(max(wait for wait, _ in measurements), 3) if measurements else None,
            "max_ready_wait_seconds": round(max(wait for _, wait in measurements), 3) if measurements else None,
        }
    return {
        "served": len(waits), "expired": expired.total(), "switches": switches,
        "switch_seconds": round(total_switch_s, 3), "service_seconds": round(total_service_s, 3),
        "makespan_seconds": round(now - started_at, 3),
        **wait_summary(waits),
        "ready_wait_p95_seconds": round(percentile_95(ready_waits), 3) if ready_waits else None,
        "profiles": profiles,
    }


def percentile_95(values):
    return sorted(values)[math.ceil(len(values) * .95) - 1]


def wait_summary(waits):
    return {"wait_p50_seconds": round(statistics.median(waits), 3) if waits else None,
            "wait_p95_seconds": round(percentile_95(waits), 3) if waits else None,
            "wait_max_seconds": round(max(waits), 3) if waits else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--initial-model", required=True, help="Profile loaded at the start of the journal window")
    parser.add_argument("--wait-seconds", type=float, default=CHAT_WAIT,
                        help="Gateway admission timeout in the recorded deployment")
    args = parser.parse_args()
    if not math.isfinite(args.wait_seconds) or args.wait_seconds < 0:
        parser.error("--wait-seconds must be a finite non-negative number")
    try:
        requests, switch_times, excluded = read_trace(sys.stdin)
    except (KeyError, TypeError, ValueError) as error:
        parser.exit(2, f"{error}\n")
    result = {"requests": len(requests), "excluded": excluded,
              "observed": {**wait_summary([request.admitted_after_s for request in requests]),
                           "ready_wait_p95_seconds": round(percentile_95(
                               [request.serving_after_s for request in requests]), 3)}}
    for policy in ("rounds", "oldest_profile_rounds", "fifo"):
        try:
            result[policy] = simulate(
                requests, args.initial_model, switch_times, rounds=policy != "fifo",
                prefer_loaded=policy == "rounds", wait_seconds=args.wait_seconds,
            )
        except ValueError as error:
            result[policy] = {"unavailable": str(error)}
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
