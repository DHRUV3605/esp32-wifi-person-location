"""Testing mode: the user moves, says where they really were, gets a score."""

import json
import time
from collections import Counter

WAIT_TIME = 3.0      # Seconds to walk to the boxes


class Test:
    def __init__(self, listen_time, file):
        self.listen_time = listen_time
        self.file = file         # The finished results are written here
        self.phase = "off"       # off, ready, wait, listen, ask, done
        self.results = []        # {"actual", "got", "heard"}
        self.start = 0.0         # When listening begins
        self.answers = []        # What the website showed while listening
        self.rows = []           # Raw data, kept in case it should be learnt
        self.got = None

    def active(self):
        return self.phase not in ("off", "done")

    def update(self, now):
        if self.phase == "wait" and now >= self.start:
            self.phase = "listen"
        if self.phase == "listen" and now > self.start + self.listen_time:
            self.phase = "ask"
            # The answer shown most of the time
            common = Counter(self.answers).most_common(1)
            self.got = list(common[0][0]) if common else None

    def add_answer(self, now, chosen):
        self.update(now)
        if self.phase == "listen":
            self.answers.append(tuple(chosen))

    def add_row(self, now, way, packets, values):
        self.update(now)
        if self.phase == "listen":
            self.rows.append([round(now - self.start, 2), way, packets]
                             + values)

    def command(self, name, trained):
        """Returns (cells, rows) when the answer should also be learnt."""
        now = time.time()
        self.update(now)
        if name == "start" and trained and not self.active():
            self.phase, self.results = "ready", []
        elif name == "go" and self.phase == "ready":
            self.phase, self.start = "wait", now + WAIT_TIME
            self.answers, self.rows, self.got = [], [], None
        elif name == "skip" and self.phase in ("wait", "listen", "ask"):
            self.phase = "ready"
        elif name == "finish" and self.active():
            self.phase = "done" if self.results else "off"
            if self.results:
                self.save()
        elif name == "close":
            self.phase = "off"
        elif (name.startswith(("answer/", "learn/"))
              and self.phase == "ask"):
            kind, text = name.split("/", 1)
            cells = ([] if text == "none" else
                     sorted({int(c) for c in text.split("-")}))
            heard = self.got is not None
            self.results.append({"actual": cells, "got": self.got or [],
                                 "heard": heard})
            self.phase = "ready"
            if kind == "learn" and cells and heard:
                return cells, self.rows
        return None

    def summary(self):
        tests = [r for r in self.results if r["heard"]]
        if not tests:
            return None
        boxes = sum(len(r["actual"]) for r in tests)
        found = sum(len(set(r["actual"]) & set(r["got"])) for r in tests)
        return {
            "tests": len(tests),
            "exact": sum(r["actual"] == r["got"] for r in tests),
            "count": sum(len(r["actual"]) == len(r["got"]) for r in tests),
            "boxes": boxes,
            "found": found,
        }

    def save(self):
        with open(self.file, "w") as f:
            json.dump({"summary": self.summary(), "tests": self.results}, f)

    def state(self, now):
        self.update(now)
        left = (self.start - now if self.phase == "wait" else
                self.start + self.listen_time - now)
        return {"phase": self.phase, "number": len(self.results) + 1,
                "left": max(0.0, left), "got": self.got,
                "results": self.results, "summary": self.summary()}
