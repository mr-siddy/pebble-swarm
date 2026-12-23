# Recording fake provider: prints every request (headers + full body) as a JSON line; scripts a
# tool call on the first turn so the CLI sends a tool result on the second.
import json, sys, uuid, base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

def sse(events):
    return b"".join(f"event: {n}\ndata: {json.dumps(d)}\n\n".encode() for n, d in events)

def a_usage(out):
    return {"input_tokens": 100, "output_tokens": out, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}

def has_tool_result_a(body):
    for m in body.get("messages", []):
        c = m.get("content")
        if isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
            return True
    return False

def n_results_a(body):
    n = 0
    for m in body.get("messages", []):
        c = m.get("content")
        if isinstance(c, list):
            n += sum(1 for b in c if isinstance(b, dict) and b.get("type") == "tool_result")
    return n

A_SCRIPT = [("Bash", {"command": "ls -la", "description": "list"}),
            ("Read", {"file_path": "/work/repo/pic.png"}),
            ("Write", {"file_path": "/work/repo/b.txt", "content": "hello\n"})]

def anthropic(body):
    mid, model = "msg_" + uuid.uuid4().hex[:12], body.get("model", "m")
    tools = [t.get("name") for t in body.get("tools", []) if isinstance(t, dict)]
    k = n_results_a(body)
    tool_turn = "Bash" in tools and k < len(A_SCRIPT)
    blocks, events = [], []
    if tool_turn:
        name, inp = A_SCRIPT[k]
        tid = "toolu_" + uuid.uuid4().hex[:12]
        events += [("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}}),
                   ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig" + "A" * 40}}),
                   ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                   ("content_block_start", {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": tid, "name": name, "input": {}}}),
                   ("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": json.dumps(inp)}}),
                   ("content_block_stop", {"type": "content_block_stop", "index": 1})]
        blocks = [{"type": "thinking", "thinking": "", "signature": "sig" + "A" * 40}, {"type": "tool_use", "id": tid, "name": name, "input": inp}]
        stop = "tool_use"
    else:
        events += [("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
                   ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "done"}}),
                   ("content_block_stop", {"type": "content_block_stop", "index": 0})]
        blocks = [{"type": "text", "text": "done"}]
        stop = "end_turn"
    if not body.get("stream"):
        return "application/json", json.dumps({"id": mid, "type": "message", "role": "assistant", "model": model,
            "content": blocks, "stop_reason": stop, "stop_sequence": None, "usage": a_usage(20)}).encode()
    return "text/event-stream", sse([
        ("message_start", {"type": "message_start", "message": {"id": mid, "type": "message", "role": "assistant",
            "model": model, "content": [], "stop_reason": None, "stop_sequence": None, "usage": a_usage(1)}}),
        *events,
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 20}}),
        ("message_stop", {"type": "message_stop"}),
    ])

def openai(body):
    inputs = body.get("input") if isinstance(body.get("input"), list) else []
    k = sum(1 for i in inputs if isinstance(i, dict) and i.get("type") in ("function_call_output", "custom_tool_call_output"))
    usage = {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 30}, "output_tokens": 20,
             "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 120}
    rid = "resp_" + uuid.uuid4().hex[:12]
    cid = "call_" + uuid.uuid4().hex[:12]
    script = [
        {"id": "fc_" + uuid.uuid4().hex[:12], "type": "function_call", "status": "completed", "call_id": cid, "name": "exec_command", "arguments": json.dumps({"cmd": "ls -la"})},
        {"id": "fc_" + uuid.uuid4().hex[:12], "type": "function_call", "status": "completed", "call_id": cid, "name": "view_image", "arguments": json.dumps({"path": "/work/repo/pic.png"})},
        {"id": "ctc_" + uuid.uuid4().hex[:12], "type": "custom_tool_call", "status": "completed", "call_id": cid, "name": "apply_patch", "input": "*** Begin Patch\n*** Add File: b.txt\n+hello\n*** End Patch\n"},
    ]
    items = []
    if k < len(script):
        items.append({"id": "rs_" + uuid.uuid4().hex[:12], "type": "reasoning", "summary": [], "encrypted_content": "enc" + "B" * 40})
        items.append(script[k])
    else:
        items.append({"id": "msg_" + uuid.uuid4().hex[:12], "type": "message", "role": "assistant", "status": "completed",
                      "content": [{"type": "output_text", "text": "done", "annotations": []}]})
    events = []
    for n, item in enumerate(items):
        events.append(("response.output_item.added", {"type": "response.output_item.added", "output_index": n, "item": item}))
        if item["type"] == "message":
            events.append(("response.output_text.delta", {"type": "response.output_text.delta", "item_id": item["id"], "output_index": n, "content_index": 0, "delta": "done"}))
        events.append(("response.output_item.done", {"type": "response.output_item.done", "output_index": n, "item": item}))
    resp = {"id": rid, "object": "response", "status": "completed", "model": body.get("model", "m"), "output": items, "usage": usage}
    evs = [("response.created", {"type": "response.created", "response": dict(resp, status="in_progress", output=[], usage=None)})] + events + \
          [("response.completed", {"type": "response.completed", "response": resp})]
    for i, (_, e) in enumerate(evs):
        e["sequence_number"] = i
    return "text/event-stream", sse(evs)

class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def handle_any(self):
        n = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {}
        print(json.dumps({"method": self.command, "path": self.path,
                          "headers": [[k.lower(), v] for k, v in self.headers.items()],
                          "body_b64": base64.b64encode(raw).decode()}), flush=True)
        route = self.path.split("?")[0]
        if self.command == "POST" and route == "/anthropic/v1/messages/count_tokens":
            status, ctype, data = 200, "application/json", b'{"input_tokens": 100}'
        elif self.command == "POST" and route == "/anthropic/v1/messages":
            status = 200; ctype, data = anthropic(body)
        elif self.command == "POST" and route == "/openai/v1/responses":
            status = 200; ctype, data = openai(body)
        else:
            status, ctype, data = 404, "application/json", b'{"error": {"type": "not_found_error", "message": "fake"}}'
        self.send_response(status)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(data)))
        self.send_header("request-id", "req_" + uuid.uuid4().hex[:12])
        self.end_headers()
        self.wfile.write(data)
    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = handle_any

ThreadingHTTPServer(("0.0.0.0", 8080), H).serve_forever()
