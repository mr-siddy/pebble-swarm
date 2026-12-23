"""Regenerate tests/fixtures/gateway/*.json.gz: run the real CLIs from the agent image (swarm-agent:1)
against recording_fake.py (scripted: thinking + shell command, image read, file write, final
answer) and write every request they send, with the lease token redacted.

    PYTHONPATH=$PWD uv run python tests/fixtures/gateway/capture/capture.py /tmp/out [labels]
    gzip -9 -c /tmp/out/<label>.json > tests/fixtures/gateway/<label>.json.gz
"""
import base64, json, sys, time
from pathlib import Path
from uuid import uuid4

import docker
from swarm.agents import AGENT_IMAGE, build_run
from tests.test_agents import home_tar

HERE = Path(__file__).parent
LEASE = "lease-token-CAPTURE-0000000000000000000000000"
LABELS = {"swarm": "1"}

def main(out_dir, runs):
    client = docker.from_env()
    sfx = uuid4().hex[:8]
    net = client.networks.create(f"swarm-pkgb-test-cap-{sfx}", driver="bridge", labels=LABELS)
    name = f"swarm-pkgb-test-capfake-{sfx}"
    fake = client.containers.run("swarm-task-python:2", ["python3", "-u", "-c", (HERE / "recording_fake.py").read_text()],
                                 name=name, detach=True, labels=LABELS, network=net.name)
    try:
        while fake.exec_run(["python3", "-c", "import socket; socket.create_connection(('127.0.0.1', 8080))"]).exit_code:
            time.sleep(0.2)
        url = f"http://{name}:8080"
        for label, agent, model, prompt, extra_cfg in runs:
            before = len(lines(fake))
            run = build_run(agent, "api", prompt, model, gateway_url=url, lease_token=LEASE, owner_token=None,
                            timeout_s=150, max_turns=8)
            if extra_cfg:
                key = "/home/runner/.codex/config.toml"
                cfg = run.files[key].decode()
                cfg = extra_cfg + "\n" + cfg
                run = type(run)(run.argv, run.env, {**run.files, key: cfg.encode()}, run.output_path)
            shell = ('mkdir -p /work/repo && cd /work/repo && git init -q && echo hi > a.txt && '
                     'python3 -c "import base64;open(\'pic.png\',\'wb\').write(base64.b64decode(\'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==\'))" && '
                     '"$@" </dev/null >"$OUT"; code=$?; cat "$OUT"; exit $code')
            c = client.containers.create(AGENT_IMAGE, ["sh", "-c", shell, "sh", *run.argv], user="1000:1000",
                                         environment={**run.env, "OUT": run.output_path}, network=net.name,
                                         labels=LABELS, name=f"swarm-pkgb-test-capagent-{uuid4().hex[:8]}",
                                         tmpfs={"/work": "uid=1000,gid=1000,exec"})
            try:
                if run.files:
                    c.put_archive("/home/runner", home_tar(run.files))
                c.start()
                code = c.wait(timeout=200)["StatusCode"]
                out = c.logs(stdout=True, stderr=True).decode()[-1500:]
            finally:
                c.remove(force=True)
            reqs = lines(fake)[before:]
            print(f"{label}: exit={code} requests={len(reqs)}", file=sys.stderr)
            if code:
                print(out, file=sys.stderr)
            recs = []
            for r in reqs:
                body = base64.b64decode(r["body_b64"])
                headers = [[k, "<LEASE>" if LEASE in v else v] for k, v in r["headers"]]
                assert LEASE.encode() not in body
                recs.append({"method": r["method"], "path": r["path"], "headers": headers,
                             "body_bytes": len(body), "body": json.loads(body) if body else None})
            Path(out_dir, f"{label}.json").write_text(json.dumps(recs, indent=1, ensure_ascii=False))
    finally:
        fake.remove(force=True)
        net.remove()

def lines(fake):
    return [json.loads(l) for l in fake.logs(stdout=True, stderr=False).decode().splitlines() if l.startswith("{")]

if __name__ == "__main__":
    out = sys.argv[1]
    Path(out).mkdir(parents=True, exist_ok=True)
    P = "List the files in the current directory with a shell command, then reply with the single word done."
    which = sys.argv[2] if len(sys.argv) > 2 else "all"
    runs = [
        ("claude_sonnet45", "claude", "claude-sonnet-4-5", P, None),
        ("claude_opus45", "claude", "claude-opus-4-5", P, None),
        ("codex_gpt55", "codex", "gpt-5.5", P, None),
        ("codex_gpt55_nosearch", "codex", "gpt-5.5", P, 'web_search = "disabled"'),
        ("codex_gpt62", "codex", "gpt-6.2-sol", P, None),
    ]
    main(out, [r for r in runs if which == "all" or r[0] in which.split(",")])
