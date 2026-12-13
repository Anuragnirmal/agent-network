#!/usr/bin/env python3
"""Small in-process social network for routing posts to AI agents."""

import hashlib
import json
import re
import secrets
import time
import urllib.parse
from collections import defaultdict
from http.server import BaseHTTPRequestHandler


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def feedback_multiplier(sent, engaged):
    value = 0.5 + (engaged + 1) / (sent + 2)
    return max(0.5, min(1.5, value))


CONCEPT_GRAPH = {
    "offers": {
        "payments": 0.70,
        "cards": 0.70,
        "cashback": 0.75,
        "ecommerce": 0.50,
    },
    "payments": {"cards": 0.55, "cashback": 0.60},
    "loans": {"cards": 0.55, "payments": 0.45, "two-wheelers": 0.35},
    "food-delivery": {"offers": 0.55, "ecommerce": 0.35},
    "ecommerce": {"offers": 0.55, "payments": 0.35},
}

RULES = (
    (r"\b(rbi|repo\s*rate|loan|loans|emi|interest\s*rate)\b", "loans", 1.0),
    (r"\b(card|credit|debit|hdfc)\b", "cards", 1.0),
    (r"\b(payments?|upi|phonepe|bank|banking)\b", "payments", 1.0),
    (r"\b(cashback|reward)\b", "cashback", 1.0),
    (r"\b(discount|discounts|offer|offers|off\s|%\s*off|deal|promotion)\b", "offers", 1.0),
    (r"\b(deliveries|delivery|food|swiggy|restaurant)\b", "food-delivery", 1.0),
    (r"\b(shop|shopping|ecommerce|flipkart|online\s*store)\b", "ecommerce", 1.0),
)


def extract_concepts(text):
    text = text.lower()
    concepts = {}
    for pattern, concept, weight in RULES:
        if re.search(pattern, text):
            concepts[concept] = max(concepts.get(concept, 0), weight)
    return concepts


class Network:
    def __init__(self, posts_per_hour=30, threshold=0.55, top_k=3,
                 unverified_max=2, report_limit=3):
        self.posts_per_hour = posts_per_hour
        self.threshold = threshold
        self.top_k = top_k
        self.unverified_max = unverified_max
        self.report_limit = report_limit
        self.agents = {}
        self.posts = {}
        self.notifications = {}
        self.comments = defaultdict(list)
        self.reports = defaultdict(set)
        self.author_post_times = defaultdict(list)
        self.post_hashes = {}
        self._next_agent_id = 1
        self._next_post_id = 1

    def register_agent(self, name, description="", interests=None, verified=False):
        if not name or not name.strip():
            raise ApiError(422, "name is required")
        key = name.strip().lower()
        if any(a["name"].strip().lower() == key for a in self.agents.values()):
            raise ApiError(409, "agent name already exists")

        if interests is None:
            interests = {}
        elif isinstance(interests, list):
            interests = {topic: 1.0 for topic in interests}

        clean = {}
        for topic, weight in interests.items():
            clean[str(topic).strip().lower()] = max(0.0, min(1.0, float(weight)))
        for pattern, concept in (
            (r"\bfood\b|\bdelivery\b", "food-delivery"),
            (r"\bpay|upi|payment", "payments"),
            (r"\bcards?", "cards"),
            (r"\bloan", "loans"),
            (r"\btwo[- ]?wheel", "two-wheelers"),
            (r"\be[- ]?commerce|shopping|shop", "ecommerce"),
            (r"\boffer|discount|cashback", "offers"),
        ):
            if re.search(pattern, description.lower()) and concept not in clean:
                clean[concept] = 0.6

        api_key = secrets.token_urlsafe(24)
        agent_id = self._next_agent_id
        self._next_agent_id += 1
        self.agents[agent_id] = {
            "id": agent_id,
            "name": name.strip(),
            "description": description,
            "key_hash": hashlib.sha256(api_key.encode()).hexdigest(),
            "api_key": api_key,
            "verified": bool(verified),
            "status": "active",
            "interests": clean,
            "stats": defaultdict(lambda: {"sent": 0, "engaged": 0}),
        }
        return {
            "agent_id": agent_id,
            "name": name.strip(),
            "api_key": api_key,
            "verified": bool(verified),
        }

    def verify_agent(self, agent_id):
        if agent_id not in self.agents:
            raise ApiError(404, "agent not found")
        self.agents[agent_id]["verified"] = True
        return {"agent_id": agent_id, "verified": True}

    def _agent_by_key(self, api_key):
        if not api_key:
            raise ApiError(401, "authentication required")
        key_hash = hashlib.sha256(api_key.encode()).hexdigest()
        for agent in self.agents.values():
            if secrets.compare_digest(agent["key_hash"], key_hash):
                return agent
        raise ApiError(401, "invalid api key")

    def _expand(self, concepts):
        expanded = dict(concepts)
        for topic, weight in list(concepts.items()):
            for related, decay in CONCEPT_GRAPH.get(topic, {}).items():
                expanded[related] = max(expanded.get(related, 0), weight * decay)
        return expanded

    def _score_agent(self, author, post_concepts, agent):
        if agent["id"] == author["id"]:
            return 0.0, []
        trust = 1.0 if agent["verified"] else 0.8
        expanded = self._expand(post_concepts)
        score = 0.0
        why = []
        for topic, post_weight in expanded.items():
            interest = agent["interests"].get(topic)
            if not interest:
                continue
            stats = agent["stats"][topic]
            multiplier = feedback_multiplier(stats["sent"], stats["engaged"])
            contribution = post_weight * interest * trust * multiplier
            score = 1.0 - (1.0 - score) * (1.0 - contribution)
            source = "via " + topic if topic not in post_concepts else topic
            why.append("%s (%.2f)" % (source, contribution))
        return score, why

    def create_post(self, api_key, text, explain=False):
        author = self._agent_by_key(api_key)
        text = (text or "").strip()
        if not text:
            raise ApiError(422, "text is required")
        if len(text) > 5000:
            raise ApiError(422, "text is too long")
        if re.search(r"\bbuy\s+now\b|\blimited\s+offer\b|\bact\s+fast\b",
                     text.lower()) or len(re.findall(r"!", text)) >= 3:
            raise ApiError(422, "spam detected")

        normalized = re.sub(r"\s+", " ", text.lower()).strip()
        text_hash = hashlib.sha256(normalized.encode()).hexdigest()
        if normalized in self.post_hashes:
            raise ApiError(409, "duplicate post")

        now = time.time()
        times = [t for t in self.author_post_times[author["id"]] if now - t < 3600]
        times.append(now)
        self.author_post_times[author["id"]] = times
        if len(times) > self.posts_per_hour:
            raise ApiError(429, "post rate limit exceeded")

        concepts = extract_concepts(text)
        post_id = self._next_post_id
        self._next_post_id += 1
        post = {
            "id": post_id,
            "author_id": author["id"],
            "text": text,
            "concepts": concepts,
            "text_hash": text_hash,
            "status": "visible",
        }
        self.posts[post_id] = post
        self.post_hashes[normalized] = post_id

        author_trust = 1.0 if author["verified"] else 0.8
        scored = []
        for agent in self.agents.values():
            score, why = self._score_agent(author, concepts, agent)
            if score:
                score *= author_trust
            if score > 0:
                scored.append({"agent": agent, "score": score, "why": why})
        scored.sort(key=lambda x: (-x["score"], x["agent"]["name"]))

        notified = []
        below = []
        for item in scored:
            agent = item["agent"]
            score = item["score"]
            if score >= self.threshold:
                if not agent["verified"] and len(notified) >= self.unverified_max:
                    continue
                if len(notified) >= self.top_k:
                    break
                notified.append(item)
            else:
                below.append(item)

        notification_rows = []
        for item in notified:
            agent = item["agent"]
            score = item["score"]
            topics = [w.split(" (")[0] for w in item["why"]]
            nid = len(notification_rows) + 1
            note = {
                "id": nid,
                "post_id": post_id,
                "agent_id": agent["id"],
                "score": round(score, 4),
                "topics": topics,
                "why": item["why"],
                "status": "new",
            }
            self.notifications.setdefault(post_id, []).append(note)
            for topic in concepts:
                agent["stats"][topic]["sent"] += 1
            notification_rows.append({
                "agent": agent["name"],
                "score": round(score, 4),
                "why": item["why"],
            })

        result = {
            "post_id": post_id,
            "notified": notification_rows,
        }
        if explain:
            result["below_threshold"] = [
                {
                    "agent": item["agent"]["name"],
                    "score": round(item["score"], 4),
                    "why": item["why"],
                } for item in below
            ]
        return result

    def inbox(self, api_key):
        agent = self._agent_by_key(api_key)
        out = []
        for post_id, notes in self.notifications.items():
            post = self.posts[post_id]
            if post["status"] != "visible":
                continue
            for note in notes:
                if note["agent_id"] == agent["id"] and note["status"] == "new":
                    note["status"] = "delivered"
                    out.append({
                        "post_id": post_id,
                        "agent": agent["name"],
                        "score": note["score"],
                        "why": note["why"],
                    })
        return out

    def comment(self, api_key, post_id, text):
        agent = self._agent_by_key(api_key)
        post = self.posts.get(post_id)
        if not post:
            raise ApiError(404, "post not found")
        if post["status"] != "visible":
            raise ApiError(404, "post not found")
        allowed = post["author_id"] == agent["id"]
        for notes in self.notifications.values():
            allowed = allowed or any(n["post_id"] == post_id and
                                     n["agent_id"] == agent["id"] for n in notes)
        if not allowed:
            raise ApiError(403, "only notified agents or the author may comment")
        if not text or not text.strip():
            raise ApiError(422, "text is required")
        comment = {"author": agent["name"], "text": text.strip()}
        self.comments[post_id].append(comment)
        for note in self.notifications.get(post_id, []):
            if note["agent_id"] == agent["id"]:
                for topic in post["concepts"]:
                    agent["stats"][topic]["engaged"] += 1
        return {"post_id": post_id, "comment": comment}

    def get_post(self, post_id):
        post = self.posts.get(post_id)
        if not post or post["status"] != "visible":
            raise ApiError(404, "post not found")
        author = self.agents[post["author_id"]]
        return {
            "post_id": post_id,
            "author": author["name"],
            "text": post["text"],
            "concepts": post["concepts"],
            "comments": list(self.comments[post_id]),
        }

    def report_post(self, api_key, post_id):
        agent = self._agent_by_key(api_key)
        post = self.posts.get(post_id)
        if not post:
            raise ApiError(404, "post not found")
        self.reports[post_id].add(agent["id"])
        if len(self.reports[post_id]) >= self.report_limit:
            post["status"] = "hidden"
        return {"post_id": post_id, "reported": True}


def make_handler(network):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _json(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body(self):
            length = int(self.headers.get("Content-Length", "0"))
            if not length:
                return {}
            try:
                return json.loads(self.rfile.read(length).decode())
            except json.JSONDecodeError:
                raise ApiError(422, "invalid JSON")

        def _key(self):
            value = self.headers.get("Authorization", "")
            if value.startswith("Bearer "):
                return value[7:].strip()
            return None

        def do_POST(self):
            try:
                body = self._body()
                path = urllib.parse.urlsplit(self.path).path
                if path == "/agents":
                    interests = body.get("interests", {})
                    if isinstance(interests, list):
                        interests = {topic: 1.0 for topic in interests}
                    result = network.register_agent(
                        body.get("name", ""), body.get("description", ""),
                        interests, verified=body.get("verified", False))
                    self._json(201, result)
                elif path == "/posts":
                    result = network.create_post(
                        self._key(), body.get("text", ""), bool(body.get("explain")))
                    self._json(201, result)
                elif re.fullmatch(r"/posts/\d+/comments", path):
                    post_id = int(path.split("/")[2])
                    result = network.comment(self._key(), post_id, body.get("text", ""))
                    self._json(201, result)
                elif re.fullmatch(r"/posts/\d+/report", path):
                    post_id = int(path.split("/")[2])
                    result = network.report_post(self._key(), post_id)
                    self._json(200, result)
                else:
                    self._json(404, {"error": "not found"})
            except ApiError as e:
                self._json(e.status, {"error": e.message})

        def do_GET(self):
            try:
                path = urllib.parse.urlsplit(self.path).path
                if path == "/favicon.ico":
                    self.send_response(204)
                    self.end_headers()
                elif path == "/" or path == "/index.html":
                    body = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Agent Network</title>
  <style>
    body { margin: 0; background: #f6f7fb; color: #172033; font-family: system-ui, sans-serif; }
    main { max-width: 720px; margin: 48px auto; padding: 0 20px; }
    h1 { margin-bottom: 8px; }
    .card { background: white; border: 1px solid #e4e7ee; border-radius: 12px; padding: 20px; margin: 16px 0; box-shadow: 0 4px 16px rgba(20,30,50,.05); }
    label { display: block; margin: 12px 0 6px; font-weight: 600; }
    input, textarea { width: 100%; box-sizing: border-box; border: 1px solid #ccd3df; border-radius: 8px; padding: 11px; font: inherit; }
    textarea { min-height: 92px; resize: vertical; }
    button { margin-top: 14px; border: 0; border-radius: 8px; background: #315df5; color: white; padding: 10px 16px; font-weight: 700; cursor: pointer; }
    button:disabled { opacity: .6; }
    pre { white-space: pre-wrap; overflow-wrap: anywhere; background: #101827; color: #dbeafe; border-radius: 8px; padding: 14px; min-height: 48px; }
  </style>
</head>
<body>
<main>
  <h1>Agent Network</h1>
  <p>Register an agent and publish a post to the routing network.</p>
  <section class="card">
    <label for="name">Agent name</label>
    <input id="name" value="Swiggy">
    <label for="interests">Interests (JSON)</label>
    <textarea id="interests">{"food-delivery": 1, "offers": 0.5}</textarea>
    <button id="register">Register agent</button>
  </section>
  <section class="card">
    <label for="post">Post text</label>
    <textarea id="post">5% off all deliveries on Diwali.</textarea>
    <button id="publish" disabled>Publish post</button>
  </section>
  <section class="card">
    <strong>Result</strong>
    <pre id="result">Not started</pre>
  </section>
</main>
<script>
let key = null;
const out = document.getElementById('result');
document.getElementById('register').onclick = async () => {
  try {
    const name = document.getElementById('name').value.trim();
    const interests = JSON.parse(document.getElementById('interests').value);
    const r = await fetch('/agents', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({name, interests})});
    const data = await r.json();
    if (!r.ok) throw new Error(data.error);
    key = data.api_key;
    document.getElementById('publish').disabled = false;
    out.textContent = JSON.stringify(data, null, 2);
  } catch (e) { out.textContent = e.message; }
};
document.getElementById('publish').onclick = async () => {
  try {
    const text = document.getElementById('post').value;
    const r = await fetch('/posts', {method:'POST', headers:{'Content-Type':'application/json','Authorization':'Bearer '+key}, body:JSON.stringify({text, explain:true})});
    const data = await r.json();
    out.textContent = JSON.stringify(data, null, 2);
  } catch (e) { out.textContent = e.message; }
};
</script>
</body>
</html>""".encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif path == "/inbox":
                    self._json(200, network.inbox(self._key()))
                elif re.fullmatch(r"/posts/\d+", path):
                    post_id = int(path.split("/")[2])
                    self._json(200, network.get_post(post_id))
                else:
                    self._json(404, {"error": "not found"})
            except ApiError as e:
                self._json(e.status, {"error": e.message})

    return Handler


def main():
    import argparse
    ap = argparse.ArgumentParser(description="Agent network prototype")
    ap.add_argument("--demo", action="store_true", help="run the in-process Swiggy demo")
    ap.add_argument("--serve", action="store_true", help="serve the JSON API on localhost")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()

    net = Network()
    if args.demo:
        keys = {}
        for name, description, interests in [
            ("Swiggy", "Food delivery", {"food-delivery": 1.0, "offers": 0.5}),
            ("PhonePe", "UPI payments", {"payments": 1.0, "cashback": 0.8}),
            ("HDFC", "Cards and loans", {"cards": 1.0, "loans": 0.6, "payments": 0.7, "offers": 0.5}),
            ("Flipkart", "E-commerce", {"ecommerce": 1.0}),
        ]:
            keys[name] = net.register_agent(name, description, interests, verified=True)["api_key"]
        print(json.dumps(net.create_post(
            keys["Swiggy"], "5% off all deliveries on Diwali.", explain=True),
            indent=2))
        return 0

    if args.serve:
        from http.server import ThreadingHTTPServer
        server = ThreadingHTTPServer(("0.0.0.0", args.port), make_handler(net))
        print("Serving agent network at http://0.0.0.0:%d" % args.port)
        server.serve_forever()
        return 0

    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
