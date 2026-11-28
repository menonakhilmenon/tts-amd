#!/usr/bin/env python3
"""The brain's hands: an MCP server (stdio, JSON-RPC 2.0) whose tools are
Ignis's ops, executed with `caller="brain"`.

Started by `claude -p --mcp-config …` from scripts/ignis-brain.py; never by a
person. The brain gets no other tool: no shell, no file access (`--tools ""`),
so everything it does to the machine goes through ignis_ops.execute(), where
privacy guards, confirm tokens and learned authority are enforced
(docs/command-protocol.md §8).

* Tools are generated from catalog("brain"): `job.dispatch` -> `job_dispatch`.
* Every MUTATING tool takes a required `reason`, shown on the approval card
  when the request is beyond Ignis's authority.
* The brain can never redeem a confirmation: no tool takes a token, and
  execute() refuses one from the brain anyway.
* At most IGNIS_BRAIN_DISPATCH_MAX new tasks per brain run (one process per
  run), so a confused plan cannot fan out.

stdlib only: it starts with every brain run."""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ignis_ops  # noqa: E402

PROTOCOL = "2025-06-18"
DISPATCH_MAX = int(os.environ.get("IGNIS_BRAIN_DISPATCH_MAX", "3"))

HINTS = {
    "needs_approval": "The user has been asked on the Ignis page, with your "
                      "reason; the card waits for their click. Do not retry or "
                      "ask again by another route. Say what you asked for and "
                      "carry on with anything else.",
    "needs_confirm": "Only the user's click on the page can confirm this "
                     "(full permissions and undo are never yours to grant). "
                     "Tell them what is waiting.",
    "limit_reached": "Stop following this task up; report to the user what "
                     "is done and what is not.",
    "private_session": "That session is private: leave it alone entirely and "
                       "do not mention its contents.",
}

TYPE_HELP = {
    "path": "absolute directory path, exactly as projects_list gives it",
}


def _schema(spec):
    """One op's args as a JSON schema the model can fill."""
    props, required = {}, []
    for key, a in (spec.args or {}).items():
        typ = a.get("type", "string")
        if typ == "session":
            p = {"type": "object",
                 "properties": {"kind": {"type": "string"},
                                "id": {"type": "string"}},
                 "required": ["kind", "id"],
                 "description": "exact session identity from agents_snapshot "
                                "(its row's kind and id)"}
        elif typ == "path":
            p = {"type": "string", "description": TYPE_HELP["path"]}
        elif typ == "array":
            item = (a.get("items") or {}).get("type", "string")
            p = {"type": "array", "items": {"type": item if item in (
                "string", "integer", "boolean") else "string"}}
        elif typ in ("integer", "boolean", "string", "object"):
            p = {"type": typ}
        else:
            p = {"type": "string"}
        if a.get("enum"):
            p["enum"] = list(a["enum"])
        if "default" in a:
            p["default"] = a["default"]
        props[key] = p
        if a.get("required"):
            required.append(key)
    if spec.mutates:
        props["reason"] = {
            "type": "string",
            "description": "one sentence for the user: why you are doing "
                           "this. Shown on the approval card if it is beyond "
                           "your authority."}
        required.append("reason")
    out = {"type": "object", "properties": props}
    if required:
        out["required"] = required
    return out


def tools():
    out = []
    for name in sorted(ignis_ops.catalog("brain")):
        spec = ignis_ops.REGISTRY[name]
        desc = spec.speech or name
        if name == "agents.snapshot":
            desc = ("The live board: every task (id, codename, agent, "
                    "project, status, last message) and agent session (kind, "
                    "id, project, status). Start here.")
        if spec.mutates:
            desc += (" Changes things: runs at once if you have earned the "
                     "authority for it, otherwise the user is asked on the "
                     "page.")
        out.append({"name": name.replace(".", "_"), "description": desc,
                    "inputSchema": _schema(spec)})
    return out


_DISPATCHED = [0]


def call(tool, arguments):
    name = tool.replace("_", ".", 1)
    spec = ignis_ops.REGISTRY.get(name)
    if spec is None or not spec.brain:
        return {"ok": False, "error": {"code": "bad_args",
                                       "message": "no such tool %r" % tool}}
    args = dict(arguments or {})
    reason = args.pop("reason", None)
    if name == "job.dispatch":
        if _DISPATCHED[0] >= DISPATCH_MAX:
            return {"ok": False, "op": name, "error": {
                "code": "limit_reached",
                "message": "at most %d new tasks per turn" % DISPATCH_MAX}}
    ctx = ignis_ops.Ctx(caller="brain", reason=reason)
    env = ignis_ops.execute(name, args, ctx)
    if name == "job.dispatch" and (env.get("ok") or (env.get("error") or {})
                                   .get("code") == "needs_approval"):
        _DISPATCHED[0] += 1
    code = (env.get("error") or {}).get("code")
    if code in HINTS:
        env["hint"] = HINTS[code]
    if env.get("confirm"):
        # The brain has no use for the token and must not hold it.
        env["confirm"] = {"expires": env["confirm"].get("expires"),
                          "ttl": env["confirm"].get("ttl")}
    return env


def _reply(rid, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": rid}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def handle(msg):
    method, rid = msg.get("method"), msg.get("id")
    if rid is None:
        return                                  # a notification
    if method == "initialize":
        want = (msg.get("params") or {}).get("protocolVersion") or PROTOCOL
        _reply(rid, {"protocolVersion": want,
                     "capabilities": {"tools": {}},
                     "serverInfo": {"name": "ignis", "version": "1"}})
    elif method == "ping":
        _reply(rid, {})
    elif method == "tools/list":
        _reply(rid, {"tools": tools()})
    elif method == "tools/call":
        p = msg.get("params") or {}
        try:
            env = call(p.get("name") or "", p.get("arguments") or {})
        except Exception as e:                                # noqa: BLE001
            env = {"ok": False, "error": {"code": "io_error",
                                          "message": repr(e)}}
        _reply(rid, {"content": [{"type": "text",
                                  "text": json.dumps(env, default=str)}],
                     "isError": not env.get("ok")})
    else:
        _reply(rid, error={"code": -32601, "message": "no method %s" % method})


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            _reply(None, error={"code": -32700, "message": "parse error"})
            continue
        if isinstance(msg, dict):
            handle(msg)


if __name__ == "__main__":
    if sys.argv[1:] == ["tools"]:
        json.dump(tools(), sys.stdout, indent=1)
        print()
    else:
        main()
