#!/usr/bin/env -S python3 -I
"""The command `swarm-say NAME "text"` in an agent's container. It only writes a file into the outbox, which swarmd reads
(swarm.session, swarm.talk), and says what happens next. What is checked here is checked again there.

Beside it is swarm-say.json, which only root can change: {"names": who can be written to, "limit": messages in this turn,
"chars": of one message, "outbox": the folder, "answering": in a turn that is only an answer, for whom}."""
import json
import os
import sys
import time


def main(argv):
    with open(os.path.join(os.path.dirname(os.path.realpath(__file__)), "swarm-say.json"), encoding="utf-8") as f:
        plan = json.load(f)
    if plan["answering"]:
        return f"Nothing was sent. You are answering {plan['answering']} now: your final message goes there by itself.", 1
    names = plan["names"]
    there = "You can write to: " + ", ".join(names) + "."
    text = " ".join(argv[1:]).encode("utf-8", "replace").decode().strip()
    if not text:
        return f'Nothing was sent. Write it like this: swarm-say NAME "text". {there}', 1
    name = next((n for n in names if n.lower() == argv[0].strip().lower()), None)
    if name is None:
        return f"Nothing was sent: there is no agent with this name that you can write to. {there}", 1
    sent = sum(n.endswith(".json") and not n.endswith("-note.json") for n in os.listdir(plan["outbox"]))       # those are of swarm-note
    if sent >= plan["limit"]:
        return f"Nothing was sent: you have written {sent} messages in this turn, and that is the limit. Go on without.", 1
    path = os.path.join(plan["outbox"], f"{time.time_ns():020d}-{os.getpid()}")
    with open(path + ".new", "w", encoding="utf-8") as f:
        json.dump({"to": name, "text": text[:plan["chars"]]}, f, ensure_ascii=False)
    os.rename(path + ".new", path + ".json")            # complete or not at all
    cut = f" Only the first {plan['chars']} characters were sent." if len(text) > plan["chars"] else ""
    return f"Sent to {name}.{cut} Go on with your work and do not wait: an answer comes later, as a message to you. If none comes, decide yourself.", 0


if __name__ == "__main__":
    said, code = main(sys.argv[1:])
    print(said)
    sys.exit(code)
