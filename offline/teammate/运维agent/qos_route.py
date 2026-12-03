"""Replay the supplied network scenario and find the K lowest-delay feasible paths."""
import argparse
import heapq
import json
from dataclasses import dataclass
from decimal import Decimal
from itertools import count
from pathlib import Path
from time import monotonic


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)


@dataclass(frozen=True)
class Quality:
    bandwidth: Decimal = Decimal("Infinity")
    delay: Decimal = Decimal(0)
    jitter_squared: Decimal = Decimal(0)
    loss: Decimal = Decimal(0)
    ber: Decimal = Decimal(0)

    def extend(self, params):
        return Quality(
            min(self.bandwidth, params["bandwidthBps"]),
            self.delay + params["delayMs"],
            self.jitter_squared + params["jitterMs"] ** 2,
            self.loss + (1 - self.loss) * params["packetLossRate"],
            self.ber + params["ber"],
        )

    def violations(self, req):
        return [key for key, violated in (
            ("bandwidthBps", self.bandwidth < req["bandwidthBps"]),
            ("delayMs", self.delay > req["delayMs"]),
            ("jitterMs", self.jitter_squared > req["jitterMs"] ** 2),
            ("packetLossRate", self.loss > req["packetLossRate"]),
            ("ber", self.ber > req["ber"]),
        ) if violated]

    def metrics(self):
        return dict(bottleneckBps=self.bandwidth, delayMs=self.delay,
                    jitterMs=self.jitter_squared.sqrt(),
                    packetLossRate=self.loss, ber=self.ber)


class Network:
    def __init__(self, topology):
        self.links = {e["linkId"]: e for e in topology["links"]}
        self.adj = {n["nodeId"]: [] for n in topology["nodes"]}
        self.down = set()
        for lid, edge in self.links.items():
            u, v = edge["srcNodeId"], edge["dstNodeId"]
            self.adj[u].append((v, lid))
            self.adj[v].append((u, lid))

    def apply(self, event):
        attrs = event["attrs"]
        lid = attrs["linkId"]
        edge = self.links[lid]
        if event["eventType"] == "link_param_change":
            for key in attrs.keys() - {"linkId"}:
                if key not in edge["params"]:
                    raise ValueError(f"Unknown link parameter: {key}")
                edge["params"][key] = attrs[key]
        elif event["eventType"] == "link_state" and attrs["state"] in ("up", "down"):
            if attrs["state"] == "down":
                self.down.add(lid)
            else:
                self.down.discard(lid)
        else:
            raise ValueError(f"Unsupported event: {event}")

    def check_reference(self, service, path):
        nodes, links = path["nodes"], path["links"]
        result = dict(pathNo=path["pathNo"], nodes=nodes, links=links, feasible=False)
        if (not nodes or nodes[0] != service["srcNodeId"] or
                nodes[-1] != service["dstNodeId"] or len(nodes) != len(links) + 1 or
                len(set(nodes)) != len(nodes)):
            return dict(result, violations=["invalidPath"])
        quality = Quality()
        for u, v, lid in zip(nodes, nodes[1:], links):
            if (v, lid) not in self.adj.get(u, ()):
                return dict(result, violations=["invalidLink"], linkId=lid)
            if lid in self.down:
                return dict(result, violations=["linkDown"], linkId=lid)
            quality = quality.extend(self.links[lid]["params"])
        violations = quality.violations(service["requirement"])
        return dict(result, feasible=not violations, violations=violations,
                    metrics=quality.metrics())

    def remaining_delay(self, dest, req, *, deadline=None):
        # A bandwidth-filtered, single-metric shortest path is a lower bound.
        dist = {dest: Decimal(0)}
        queue = [(dist[dest], dest)]
        while queue:
            if deadline is not None and monotonic() >= deadline:
                return None
            cost, u = heapq.heappop(queue)
            if cost != dist[u]:
                continue
            for v, lid in self.adj[u]:
                p = self.links[lid]["params"]
                if lid in self.down or p["bandwidthBps"] < req["bandwidthBps"]:
                    continue
                new = cost + p["delayMs"]
                if v not in dist or new < dist[v]:
                    dist[v] = new
                    heapq.heappush(queue, (new, v))
        return dist

    def route(self, service, references, k, *, max_expansions=None, deadline=None):
        if max_expansions is not None and max_expansions < 1:
            raise ValueError("max_expansions must be positive")
        src, dst, req = service["srcNodeId"], service["dstNodeId"], service["requirement"]
        checked = [self.check_reference(service, path) for path in references]
        best = {}
        reference_ids = {tuple(p["links"]): p["pathNo"] for p in checked}

        def rank(path):
            return (path["metrics"]["delayMs"], len(path["links"]), tuple(path["links"]))

        def consider(nodes, links, metrics):
            key = tuple(links)
            best[key] = dict(nodes=nodes, links=links, metrics=metrics,
                             initialReferenceNo=reference_ids.get(key))
            if len(best) > k:
                del best[max(best, key=lambda seq: rank(best[seq]))]

        for p in checked:
            if p["feasible"]:
                consider(p["nodes"], p["links"], p["metrics"])

        lower = self.remaining_delay(dst, req, deadline=deadline)
        serial = count()
        queue = []
        expansions = 0
        limit = "DEADLINE" if lower is None else None
        if lower is not None and src in lower:
            queue.append((lower[src], next(serial), (src,), (), Quality()))
        while queue:
            cap = max(p["metrics"]["delayMs"] for p in best.values()) if len(best) == k else req["delayMs"]
            if queue[0][0] > cap:
                break
            if deadline is not None and monotonic() >= deadline:
                limit = "DEADLINE"
                break
            if max_expansions is not None and expansions >= max_expansions:
                limit = "MAX_EXPANSIONS"
                break
            _, _, nodes, links, quality = heapq.heappop(queue)
            expansions += 1
            u = nodes[-1]
            if u == dst:
                consider(nodes, links, quality.metrics())
                continue
            for v, lid in self.adj[u]:
                if lid in self.down or v in nodes or v not in lower:
                    continue
                new = quality.extend(self.links[lid]["params"])
                bound = new.delay + lower[v]
                if bound <= cap and not new.violations(req):
                    heapq.heappush(queue, (bound, next(serial), nodes + (v,),
                                           links + (lid,), new))
        result = dict(feasible=bool(best), routes=sorted(best.values(), key=rank),
                      initialReferences=checked)
        if max_expansions is not None or deadline is not None:
            result.update(expansionsUsed=expansions, limitReason=limit)
        return result


def replay(directory, script, service_id, k):
    graph = Network(read_json(directory / "net-topo.json"))
    services = read_json(directory / "bg-service.json")
    refs = {s["serviceId"]: s["paths"] for s in read_json(directory / "service-paths.json")["services"]}
    events = sorted(read_json(directory / "scripts" / script), key=lambda e: e["time"])
    selected = services if service_id == "ALL" else [s for s in services if s["serviceId"] == service_id]
    if not selected:
        raise ValueError(f"Unknown service: {service_id}")
    stages = []
    for event in [None, *events]:
        if event is not None:
            graph.apply(event)
        t = event["time"] if event else 0
        results = {s["serviceId"]: graph.route(s, refs.get(s["serviceId"], []), k)
                   for s in selected if s["startAtSec"] <= t}
        stages.append(dict(timeSec=t, event=event, results=results))
    return dict(script=script, topK=k, bandwidthModel="per-service, no reservations",
                services=selected, stages=stages)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", type=Path, help="directory containing net-topo.json")
    parser.add_argument("--service", default="TSV0009", help="service ID, or ALL for independent checks")
    parser.add_argument("--script", default="script-01.json")
    parser.add_argument("--top-k", type=int, default=2)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.top_k < 1:
        parser.error("--top-k must be positive")
    report = replay(args.scenario, args.script, args.service, args.top_k)
    rendered = json.dumps(report, ensure_ascii=False, indent=2, default=float, allow_nan=False)
    if args.output:
        args.output.write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)


if __name__ == "__main__":
    main()
