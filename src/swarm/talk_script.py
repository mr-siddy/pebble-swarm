"""Runs an agent's CLI in its container and tells it what a person says meanwhile: python3 -I THIS, as the agent's user.

argv: a JSON object, then the command of the CLI.
  {"inbox": a folder only root can write to, "output": the file stdout goes to, "session": the CLI's id of the
   conversation or "", "resume": the command that goes on with it, with {session} and {message} in it}

A message is a file <n>.json in the inbox: {"id", "text"}. Neither CLI takes a message while it works without a
terminal, but both keep the conversation when they are interrupted (measured with claude 2.1.353 and codex 0.179.0:
they end within 0.2 s and leave no command running). So: interrupt it, then go on with the message. It is not
interrupted before its first answer, because only then it is sure to have kept what it was asked. A message that
comes as it finishes is told in the same way. `{"type": "swarm.told", "id"}` in the output says which were delivered;
one that is not named there was not.
"""
import json
import os
import signal
import subprocess
import sys
import time

LOOK_S = 0.2
GIVE_UP_S = 15          # an interrupted CLI that does not end is killed
AT_ONCE = 90_000         # bytes: Linux takes 128 KiB in one argument
SESSION_EVENTS = {"thread.started": "thread_id", "system": "session_id"}


class Output:
    """What the CLI printed so far: the id of its conversation, and whether it answered yet."""

    def __init__(self, path, session):
        self.path, self.session, self.at, self.rest, self.answered = path, session, 0, b"", False

    def look(self):
        with open(self.path, "rb") as f:
            f.seek(self.at)
            new = f.read(1 << 22)
        self.at += len(new)
        *lines, self.rest = (self.rest + new).split(b"\n")
        for line in lines:
            try:
                event = json.loads(line)
                kind = event["type"]
            except (ValueError, KeyError, TypeError):
                continue
            if kind in ("assistant", "result") or str(kind).startswith(("item.", "turn.completed")):
                self.answered = True
            if isinstance(found := event.get(SESSION_EVENTS.get(kind, "")), str) and found:
                self.session = self.session or found


def waiting(inbox, told):
    out, size = [], 0
    for name in sorted(os.listdir(inbox), key=lambda n: (len(n), n)):
        if name.endswith(".json") and name not in told:
            with open(os.path.join(inbox, name), encoding="utf-8") as f:
                m = json.load(f)
            size += len(m["text"].encode())
            if out and size > AT_ONCE:
                break
            out.append((name, m))
    return out


def main():
    plan, command = json.loads(sys.argv[1]), sys.argv[2:]
    out, told, stop = Output(plan["output"], plan["session"]), set(), []
    child = subprocess.Popen(command, stdin=subprocess.DEVNULL)

    def ended(sig, _frame):         # our own end: it is the child's, too
        stop.append(sig)
        child.send_signal(sig)
    signal.signal(signal.SIGTERM, ended)
    signal.signal(signal.SIGINT, ended)

    while True:
        code = child.poll()
        out.look()
        new = [] if stop else waiting(plan["inbox"], told)
        if new and out.answered and out.session:
            if code is None:
                child.send_signal(signal.SIGINT)
                try:
                    child.wait(GIVE_UP_S)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
            if stop:
                continue
            lines = "".join(json.dumps({"type": "swarm.told", "id": m["id"]}) + "\n" for _, m in new)
            os.write(1, ("\n" + lines).encode())        # it may have been stopped in the middle of a line
            told.update(name for name, _ in new)
            message = "\n\n".join(m["text"] for _, m in new)
            child = subprocess.Popen([a.replace("{session}", out.session) if a != "{message}" else message for a in plan["resume"]],
                                     stdin=subprocess.DEVNULL)
            continue
        if code is not None:
            sys.exit(code if code >= 0 else 128 - code)
        time.sleep(LOOK_S)


if __name__ == "__main__":
    main()
