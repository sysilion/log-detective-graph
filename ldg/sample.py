"""Synthetic sample data: an online shop's logs, Jenkins builds, git commits and service topology.

Everything here is made up. Nothing comes from a real system.

The story (all times UTC):

  12-02 12:00  normal traffic; inventory logs a chronic, harmless `RedisConnectionResetException` every few minutes
  12-03 13:41  Jenkins `payment-service-deploy #418` ships payment v2.14.0 as a canary to prod-app-05/06.
               One of its commits makes the idempotency-key validator strict (UUIDv7 only).
  13:42        payment on the canary hosts starts rejecting checkout's legacy keys, retries against the
               acme-pay SDK and stalls; only the traces routed to prod-app-05/06 fail.
  13:58        `notification-deploy #77` ships notification v3.2.0 (red herring: closest deploy before the alert)
  14:00-14:30  lunch peak: checkout times out on payment, api-gateway returns 502, order-worker capture fails
  14:05        the alert fires on checkout ("why is checkout failing?")
  14:08-14:20  a coincidental burst of the chronic Redis resets (red herring: top error count in the window)
  14:31        `payment-service-deploy #419` rolls the canary back to v2.13.2; errors stop.
"""
from __future__ import annotations

import hashlib
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

UTC = timezone.utc
START = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
END = datetime(2026, 12, 3, 16, 0, tzinfo=UTC)

TOPOLOGY = {
    "services": [
        {"name": "api-gateway", "team": "edge", "tier": 1, "repo": "shop/api-gateway"},
        {"name": "checkout", "team": "orders", "tier": 1, "repo": "shop/checkout-service"},
        {"name": "payment", "team": "payments", "tier": 1, "repo": "shop/payment-service"},
        {"name": "inventory", "team": "orders", "tier": 2, "repo": "shop/inventory-service"},
        {"name": "order-worker", "team": "orders", "tier": 2, "repo": "shop/order-worker"},
        {"name": "notification", "team": "growth", "tier": 3, "repo": "shop/notification-service"},
        {"name": "catalog", "team": "growth", "tier": 2, "repo": "shop/catalog-service"},
        {"name": "auth", "team": "edge", "tier": 1, "repo": "shop/auth-service"},
    ],
    "resources": [
        {"name": "payment-db", "kind": "postgres"},
        {"name": "redis-cache", "kind": "redis"},
        {"name": "kafka:orders", "kind": "kafka-topic"},
        {"name": "acme-pay", "kind": "external-api"},
    ],
    "calls": [
        ["api-gateway", "checkout"], ["api-gateway", "catalog"], ["api-gateway", "auth"],
        ["checkout", "payment"], ["checkout", "inventory"], ["order-worker", "payment"],
        ["order-worker", "notification"], ["catalog", "inventory"],
    ],
    "uses": [
        ["payment", "payment-db"], ["payment", "acme-pay"], ["inventory", "redis-cache"],
        ["catalog", "redis-cache"], ["checkout", "kafka:orders"], ["order-worker", "kafka:orders"],
    ],
    "hosts": [
        {"name": f"prod-app-0{i}", "zone": "zone-a" if i % 2 else "zone-b"} for i in range(1, 9)
    ],
    "placement": {
        "api-gateway": ["prod-app-01", "prod-app-02"],
        "checkout": ["prod-app-01", "prod-app-02", "prod-app-03"],
        "payment": ["prod-app-03", "prod-app-04", "prod-app-05", "prod-app-06"],
        "inventory": ["prod-app-05", "prod-app-06"],
        "order-worker": ["prod-app-07"],
        "notification": ["prod-app-08"],
        "catalog": ["prod-app-07"],
        "auth": ["prod-app-08"],
    },
}

BASE_VERSION = {"api-gateway": "4.2.0", "checkout": "5.1.0", "payment": "2.13.2", "inventory": "1.8.0",
                "order-worker": "3.0.4", "notification": "3.1.9", "catalog": "2.2.1", "auth": "6.0.3"}


def t(day: int, h: int, m: int, s: int = 0) -> datetime:
    return datetime(2026, 12, day, h, m, s, tzinfo=UTC)


def sha(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()


# Jenkins builds. Deploy jobs carry TARGET_HOSTS / VERSION parameters, like a parameterized pipeline.
BUILDS = [
    # (job, number, service, version, when, hosts, commits[(msg, author, files)])
    ("inventory-deploy", 203, "inventory", "1.8.0", t(2, 12, 30), ["prod-app-05", "prod-app-06"],
     [("Cache SKU stock levels for 30s", "sam.lee", ["src/main/java/shop/inventory/StockCache.java"])]),
    ("payment-service-deploy", 417, "payment", "2.13.2", t(2, 15, 10), ["prod-app-03", "prod-app-04", "prod-app-05", "prod-app-06"],
     [("Log acme-pay request ids", "mira.k", ["src/main/java/shop/payment/AcmePayClient.java"])]),
    ("catalog-deploy", 88, "catalog", "2.2.1", t(2, 17, 45), ["prod-app-07"],
     [("Fix image URL for sold-out items", "jordan.p", ["src/catalog/images.py"])]),
    ("checkout-deploy", 989, "checkout", "5.1.0", t(3, 9, 20), ["prod-app-01", "prod-app-02", "prod-app-03"],
     [("Show delivery estimate on the review step", "jordan.p", ["src/checkout/review.ts"])]),
    ("payment-service-deploy", 418, "payment", "2.14.0", t(3, 13, 41, 20), ["prod-app-05", "prod-app-06"],
     [("Upgrade acme-pay SDK to 5.0 (built-in retries)", "mira.k",
       ["build.gradle", "src/main/java/shop/payment/AcmePayClient.java"]),
      ("Validate idempotency keys strictly: UUIDv7 only", "mira.k",
       ["src/main/java/shop/payment/IdempotencyValidator.java", "src/test/java/shop/payment/IdempotencyValidatorTest.java"]),
      ("Fix typo in README", "dev-bot", ["README.md"])]),
    ("notification-deploy", 77, "notification", "3.2.0", t(3, 13, 58, 10), ["prod-app-08"],
     [("New order-shipped email template", "sam.lee", ["templates/order_shipped.html", "src/notify/render.py"])]),
    ("payment-service-deploy", 419, "payment", "2.13.2", t(3, 14, 31, 40), ["prod-app-05", "prod-app-06"],
     [("Rollback canary to 2.13.2", "ops-bot", [])]),
]

# Past postmortems: the incident memory the agent searches by similarity.
PAST_INCIDENTS = [
    {"id": "INC-2026-0914", "title": "Order capture failures after payment request validation change",
     "date": "2026-09-14", "service": "payment", "severity": "SEV2",
     "summary": "payment v2.11.0 tightened request validation and rejected capture requests from order-worker that "
                "used the old idempotency key format; order-worker retried and filled the DLQ.",
     "resolution": "Rolled back payment to v2.10.4. Follow-up: contract test between payment and its callers "
                   "for idempotency key formats.",
     "signature_hint": "IdempotencyKeyFormatException idempotency key is not valid"},
    {"id": "INC-2026-1027", "title": "Chronic redis connection resets on inventory",
     "date": "2026-10-27", "service": "inventory", "severity": "SEV4",
     "summary": "redis-cache closes idle connections after 300s; the inventory pool reconnects. "
                "RedisConnectionResetException is logged but requests succeed on retry.",
     "resolution": "Known and harmless. Ticket OPS-311 tracks lowering the log level.",
     "signature_hint": "RedisConnectionResetException Connection reset by peer redis-cache"},
    {"id": "INC-2026-1102", "title": "Checkout latency from a slow acme-pay region",
     "date": "2026-11-02", "service": "checkout", "severity": "SEV3",
     "summary": "acme-pay eu-west degraded; checkout timed out waiting for payment authorizations.",
     "resolution": "acme-pay fixed it on their side; we added a status-page check to the runbook.",
     "signature_hint": "UpstreamTimeoutException payment timed out acme-pay latency"},
]


class Gen:
    def __init__(self, seed: int = 42):
        self.r = random.Random(seed)
        self.docs: list[dict] = []
        self.n = 0

    def tid(self) -> str:
        return "%032x" % self.r.getrandbits(128)

    def version_at(self, service: str, host: str, when: datetime) -> str:
        v = BASE_VERSION[service]
        for job, num, svc, ver, at, hosts, _ in BUILDS:
            if svc == service and host in hosts and at <= when:
                v = ver
        return v

    def doc(self, when: datetime, service: str, host: str, level: str, message: str, trace: str | None = None,
            error: tuple[str, str] | None = None, http: tuple[str, str, int, float] | None = None) -> None:
        self.n += 1
        src: dict = {"@timestamp": when.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                     "service": {"name": service, "version": self.version_at(service, host, when),
                                 "environment": "prod"},
                     "host": {"name": host}, "log": {"level": level}, "message": message,
                     "ecs": {"version": "8.11"}}
        if trace:
            src["trace"] = {"id": trace}
            src["span"] = {"id": "%016x" % self.r.getrandbits(64)}
        if error:
            src["error"] = {"type": error[0], "message": error[1],
                            "stack_trace": f"{error[0]}: {error[1]}\n\tat shop.{service.replace('-', '')}.Handler.handle(Handler.java:{self.r.randint(40, 400)})"}
        if http:
            method, path, status, ms = http
            src["http"] = {"request": {"method": method}, "response": {"status_code": status}}
            src["url"] = {"path": path}
            src["event"] = {"duration": int(ms * 1_000_000)}
        day = when.strftime("%Y.%m.%d")
        self.docs.append({"_index": f"logs-{service}-{day}", "_id": sha(f"{self.n}")[:20], "_source": src})

    def host(self, service: str) -> str:
        return self.r.choice(TOPOLOGY["placement"][service])

    def run(self) -> list[dict]:
        r = self.r
        when = START
        while when < END:
            self.minute(when)
            when += timedelta(minutes=1)
        self.docs.sort(key=lambda d: d["_source"]["@timestamp"])
        return self.docs

    def lunch(self, when: datetime) -> float:
        """Traffic multiplier: a lunch peak on 12-03 14:00-14:30."""
        if t(3, 14, 0) <= when < t(3, 14, 30):
            return 2.5
        return 1.0

    def minute(self, m: datetime) -> None:
        r = self.r
        at = lambda: m + timedelta(seconds=r.uniform(0, 59.9))  # noqa: E731
        # healthy traffic: a sampled INFO access line per service every few minutes
        if m.minute % 3 == 0:
            for svc, path in [("api-gateway", "/api/checkout"), ("checkout", "/checkout/submit"),
                              ("payment", "/payments/authorize"), ("inventory", "/stock/reserve"),
                              ("catalog", "/products"), ("auth", "/token/refresh")]:
                self.doc(at(), svc, self.host(svc), "INFO", f"{path} completed", self.tid(),
                         http=("POST" if svc != "catalog" else "GET", path, 200, r.uniform(15, 120)))
            self.doc(at(), "order-worker", "prod-app-07", "INFO", "captured payment for order batch", self.tid())
            self.doc(at(), "notification", "prod-app-08", "INFO", "sent order-confirmation email", self.tid())

        # chronic: inventory redis resets every few minutes (and a coincidental burst 14:08-14:20)
        burst = t(3, 14, 8) <= m < t(3, 14, 20)
        if r.random() < (0.9 if burst else 0.22):
            for _ in range(r.randint(2, 5) if burst else 1):
                self.doc(at(), "inventory", self.host("inventory"), "ERROR",
                         "redis command failed, reconnecting: Connection reset by peer (redis-cache:6379)",
                         error=("RedisConnectionResetException", "Connection reset by peer (redis-cache:6379)"))
        # chronic: payment warns about acme-pay latency now and then
        if r.random() < 0.05:
            ms = r.randint(900, 1600)
            self.doc(at(), "payment", self.host("payment"), "WARN", f"acme-pay authorize slow: {ms}ms (threshold 800ms)")
        # chronic: auth token refresh warning
        if r.random() < 0.03:
            self.doc(at(), "auth", "prod-app-08", "WARN",
                     f"refresh token expired for session {r.getrandbits(48):012x}; forcing re-login")

        # the incident: payment canary (prod-app-05/06 on v2.14.0) rejects checkout's legacy keys
        canary_live = t(3, 13, 42) <= m < t(3, 14, 32)
        if canary_live:
            rate = 0.7 if m < t(3, 14, 0) else 4.0 * self.lunch(m) / 2.5 + 1.5
            k = int(rate) + (1 if r.random() < rate - int(rate) else 0)
            if m == t(3, 13, 42):
                k = max(k, 1)
            for _ in range(k):
                self.failed_checkout(at())
            if m >= t(3, 13, 50) and r.random() < 0.5:
                self.failed_capture(at())
        if t(3, 13, 58, 30) <= m < t(3, 14, 3):
            # notification restarted after its deploy: a couple of harmless warnings
            if r.random() < 0.5:
                self.doc(at(), "notification", "prod-app-08", "WARN",
                         "template cache cold after restart; rendering order_shipped from disk")

    def failed_checkout(self, when: datetime) -> None:
        r = self.r
        trace = self.tid()
        host = r.choice(["prod-app-05", "prod-app-06"])
        key = f"ord-{r.randint(1000000, 9999999)}-{r.randint(1, 3)}"
        p0 = when
        self.doc(p0, "payment", host, "WARN", f"idempotency key '{key}' rejected by validator; retrying via acme-pay SDK",
                 trace)
        self.doc(p0 + timedelta(milliseconds=r.randint(900, 1400)), "payment", host, "ERROR",
                 f"authorize failed: IdempotencyKeyFormatException: idempotency key '{key}' is not a valid UUIDv7",
                 trace, error=("IdempotencyKeyFormatException", f"idempotency key '{key}' is not a valid UUIDv7"),
                 http=("POST", "/payments/authorize", 500, r.uniform(2900, 3400)))
        ch = r.choice(TOPOLOGY["placement"]["checkout"])
        self.doc(p0 + timedelta(milliseconds=3005), "checkout", ch, "ERROR",
                 "payment call timed out after 3000ms (POST /payments/authorize)", trace,
                 error=("UpstreamTimeoutException", "payment call timed out after 3000ms"),
                 http=("POST", "/checkout/submit", 504, 3004.0))
        gw = r.choice(TOPOLOGY["placement"]["api-gateway"])
        self.doc(p0 + timedelta(milliseconds=3012), "api-gateway", gw, "ERROR",
                 "upstream checkout returned 504 for POST /api/checkout; responding 502", trace,
                 error=("BadGatewayError", "upstream checkout returned 504"),
                 http=("POST", "/api/checkout", 502, 3011.0))

    def failed_capture(self, when: datetime) -> None:
        r = self.r
        trace = self.tid()
        host = r.choice(["prod-app-05", "prod-app-06"])
        key = f"cap-{r.randint(100000, 999999)}"
        self.doc(when, "payment", host, "ERROR",
                 f"capture failed: IdempotencyKeyFormatException: idempotency key '{key}' is not a valid UUIDv7",
                 trace, error=("IdempotencyKeyFormatException", f"idempotency key '{key}' is not a valid UUIDv7"),
                 http=("POST", "/payments/capture", 500, r.uniform(1200, 2000)))
        self.doc(when + timedelta(milliseconds=r.randint(1300, 2100)), "order-worker", "prod-app-07", "ERROR",
                 f"capture for order {r.randint(100000, 999999)} failed (payment 500); moved to DLQ orders.capture.dlq",
                 trace, error=("PaymentCaptureFailedException", "payment returned 500"))


def jenkins_builds() -> list[dict]:
    """Records shaped like Jenkins' `/job/<name>/<n>/api/json` (trimmed)."""
    out = []
    for job, num, svc, ver, at, hosts, commits in BUILDS:
        items = []
        for i, (msg, author, files) in enumerate(commits):
            cid = sha(f"{job}{num}{i}{msg}")
            items.append({"commitId": cid, "msg": msg, "author": {"fullName": author},
                          "timestamp": int((at - timedelta(hours=2, minutes=7 * (i + 1))).timestamp() * 1000),
                          "affectedPaths": files})
        repo = next(s["repo"] for s in TOPOLOGY["services"] if s["name"] == svc)
        out.append({
            "_class": "org.jenkinsci.plugins.workflow.job.WorkflowRun",
            "fullDisplayName": f"{job} #{num}", "number": num, "result": "SUCCESS",
            "timestamp": int((at - timedelta(minutes=6)).timestamp() * 1000), "duration": 6 * 60 * 1000,
            "url": f"https://jenkins.example.invalid/job/{job}/{num}/",
            "actions": [{"_class": "hudson.model.ParametersAction", "parameters": [
                {"name": "SERVICE", "value": svc}, {"name": "VERSION", "value": ver},
                {"name": "TARGET_HOSTS", "value": ",".join(hosts)}, {"name": "ENV", "value": "prod"},
                {"name": "DEPLOYED_AT", "value": at.isoformat().replace("+00:00", "Z")}]},
                {"_class": "hudson.plugins.git.util.BuildData", "remoteUrls": [f"https://git.example.invalid/{repo}.git"]}],
            "changeSets": [{"kind": "git", "items": items}],
        })
    return out


def generate(out_dir: str | Path, seed: int = 42) -> dict:
    out = Path(out_dir)
    (out / "logs").mkdir(parents=True, exist_ok=True)
    docs = Gen(seed).run()
    by_day: dict[str, list[dict]] = {}
    for d in docs:
        by_day.setdefault(d["_source"]["@timestamp"][:10], []).append(d)
    for day, rows in by_day.items():
        with open(out / "logs" / f"es-export-{day}.jsonl", "w") as f:
            for row in rows:
                f.write(json.dumps(row, separators=(",", ":")) + "\n")
    (out / "jenkins-builds.json").write_text(json.dumps(jenkins_builds(), indent=1) + "\n")
    (out / "topology.json").write_text(json.dumps(TOPOLOGY, indent=1) + "\n")
    (out / "past-incidents.json").write_text(json.dumps(PAST_INCIDENTS, indent=1) + "\n")
    return {"log_docs": len(docs), "builds": len(BUILDS), "days": sorted(by_day)}
