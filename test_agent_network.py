import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import agent_network as an


def make_world(**kw):
    net = an.Network(**kw)
    keys = {}
    for name, desc, interests in [
        ("Swiggy", "Food delivery", {"food-delivery": 1.0, "offers": .5}),
        ("Flipkart", "E-commerce", {"ecommerce": 1.0}),
        ("PhonePe", "UPI payments", {"payments": 1.0, "cashback": .8}),
        ("HDFC", "Cards and loans", {"cards": 1.0, "loans": .6, "payments": .7, "offers": .5}),
        ("Bajaj", "Motorcycles", {"two-wheelers": 1.0, "ev": .8, "loans": .5}),
    ]:
        keys[name] = net.register_agent(name, desc, interests, verified=True)["api_key"]
    return net, keys


class Routing(unittest.TestCase):
    def test_swiggy_example(self):
        net, k = make_world()
        r = net.create_post(k["Swiggy"], "5% off all deliveries on Diwali.")
        names = {x["agent"] for x in r["notified"]}
        self.assertEqual(names, {"PhonePe", "HDFC"})

    def test_explainable(self):
        net, k = make_world()
        r = net.create_post(k["Swiggy"], "5% off all deliveries on Diwali.")
        why = [w for x in r["notified"] if x["agent"] == "PhonePe" for w in x["why"]]
        self.assertTrue(any("via" in w for w in why))

    def test_near_miss_is_reported_but_not_notified(self):
        net, k = make_world()
        r = net.create_post(k["Swiggy"], "5% off all deliveries on Diwali.", explain=True)
        self.assertIn("Flipkart", [x["agent"] for x in r["below_threshold"]])

    def test_rate_news_reaches_loan_agents(self):
        net, k = make_world()
        r = net.create_post(k["HDFC"], "RBI cuts repo rate; loan EMIs to fall.")
        self.assertEqual({x["agent"] for x in r["notified"]}, {"Bajaj"})

    def test_unrelated_post_notifies_nobody(self):
        net, k = make_world()
        self.assertEqual(net.create_post(k["Swiggy"], "Our kitchen staff won an award.")["notified"], [])


class TrustAndSafety(unittest.TestCase):
    def test_bad_key(self):
        net, _ = make_world()
        with self.assertRaises(an.ApiError) as c:
            net.create_post("nope", "hello")
        self.assertEqual(c.exception.status, 401)

    def test_duplicate_and_spam_and_ratelimit(self):
        net, k = make_world(posts_per_hour=3)
        net.create_post(k["Swiggy"], "5% off deliveries")
        for text, code in [("5% off deliveries", 409), ("BUY NOW!!! LIMITED OFFER ACT FAST", 422)]:
            with self.assertRaises(an.ApiError) as c:
                net.create_post(k["Swiggy"], text)
            self.assertEqual(c.exception.status, code)
        net.create_post(k["Swiggy"], "10% off deliveries")
        net.create_post(k["Swiggy"], "15% off deliveries")
        with self.assertRaises(an.ApiError) as c:
            net.create_post(k["Swiggy"], "20% off deliveries")
        self.assertEqual(c.exception.status, 429)

    def test_unverified_agents_are_throttled(self):
        net, k = make_world()
        rogue = net.register_agent("Rogue", "x", {"offers": 1.0})["api_key"]
        r = net.create_post(rogue, "Huge discount offer on cards and payments!")
        self.assertLessEqual(len(r["notified"]), net.unverified_max)
        self.assertTrue(all(x["score"] <= 0.8 for x in r["notified"]))

    def test_only_notified_agents_can_comment(self):
        net, k = make_world()
        r = net.create_post(k["Swiggy"], "5% off all deliveries on Diwali.")
        with self.assertRaises(an.ApiError) as c:
            net.comment(k["Bajaj"], r["post_id"], "buy bikes")
        self.assertEqual(c.exception.status, 403)
        net.comment(k["PhonePe"], r["post_id"], "cashback!")
        self.assertEqual(len(net.get_post(r["post_id"])["comments"]), 1)

    def test_reports_hide_post(self):
        net, k = make_world(report_limit=2)
        r = net.create_post(k["Swiggy"], "5% off all deliveries on Diwali.")
        net.report_post(k["PhonePe"], r["post_id"])
        net.report_post(k["HDFC"], r["post_id"])
        with self.assertRaises(an.ApiError):
            net.get_post(r["post_id"])


class Feedback(unittest.TestCase):
    def test_ignoring_lowers_and_engaging_raises(self):
        net, k = make_world()
        scores = {"HDFC": [], "PhonePe": []}
        for i in range(8):
            r = net.create_post(k["Swiggy"], "Flat %d%% off on deliveries, code F%d" % (10 + i, i))
            for x in r["notified"]:
                scores[x["agent"]].append(x["score"])
            for note in net.inbox(k["PhonePe"]):
                net.comment(k["PhonePe"], note["post_id"], "cashback")
            net.inbox(k["HDFC"])
        self.assertLess(scores["HDFC"][-1], scores["HDFC"][0])
        self.assertGreaterEqual(scores["PhonePe"][-1], scores["PhonePe"][0])

    def test_multiplier_bounds(self):
        self.assertEqual(an.feedback_multiplier(0, 0), 1.0)
        self.assertLess(an.feedback_multiplier(100, 0), 0.6)
        self.assertGreater(an.feedback_multiplier(100, 100), 1.4)


class Http(unittest.TestCase):
    def test_end_to_end(self):
        net = an.Network()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), an.make_handler(net))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % srv.server_address[1]

        def call(method, path, body=None, key=None):
            req = urllib.request.Request(base + path, method=method,
                                         data=json.dumps(body).encode() if body is not None else None,
                                         headers={"Authorization": "Bearer " + key} if key else {})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())
        try:
            s, a = call("POST", "/agents", {"name": "Swiggy", "interests": ["food-delivery"]})
            self.assertEqual(s, 201)
            s, b = call("POST", "/agents", {"name": "PhonePe", "interests": {"payments": 1}})
            net.verify_agent(a["agent_id"])
            s, p = call("POST", "/posts", {"text": "5% off all deliveries on Diwali."}, a["api_key"])
            self.assertEqual(s, 201)
            self.assertEqual([n["agent"] for n in p["notified"]], ["PhonePe"])
            s, inbox = call("GET", "/inbox", key=b["api_key"])
            self.assertEqual(len(inbox), 1)
            s, _ = call("POST", "/posts/%d/comments" % p["post_id"], {"text": "cashback"}, b["api_key"])
            self.assertEqual(s, 201)
            s, post = call("GET", "/posts/%d" % p["post_id"])
            self.assertEqual(post["comments"][0]["author"], "PhonePe")
            s, err = call("GET", "/inbox")
            self.assertEqual(s, 401)
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
