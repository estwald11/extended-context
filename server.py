"""Extended context as a tool: an MCP server that an agent (Claude Code, Claude desktop, Codex, any other) starts and talks to over stdin and stdout. The agent needs no access to the project folder.

  python agents.py connect "folder"     makes a folder in which an agent has this tool
"""
import json, os, re, sys, threading, time

# The two pipes belong to the protocol alone: whatever else is printed, also by programs that are started, goes to stderr, and nobody else reads from stdin.
INPUT, OUTPUT = os.fdopen(os.dup(0), "r", encoding="utf8", newline="\n"), os.fdopen(os.dup(1), "w", encoding="utf8", newline="\n")
_null = os.open(os.devnull, os.O_RDONLY)
os.dup2(_null, 0)
os.dup2(2, 1)
sys.stdout = sys.stderr

ABOUT = """The whole project is in the context of this tool; it takes the place of the project folder. The documents (PDF, drawings, Excel, Word, mails, photos) are divided among subagents, each of which holds its part in full. For anything about the project ask here, as you would open and search files if you had the folder; what to do with the facts is up to you.

Send the user's short question directly to ask. All addressed agents run concurrently. Wait for the single complete result before answering. If a request fails, report the incomplete search. For follow-up questions include just enough context to identify the topic.

They report what stands in their files, with document and page, and do not conclude. They remember nothing: each question must be complete. Only verbatim excerpts matched to the cited page or sheet are returned."""

ALWAYS = {"anthropic/alwaysLoad": True}  # Claude Code shows the tool to the model from the start, instead of letting it search for it
TOOLS = [
    dict(name="ask", _meta=ALWAYS, title="Ask the project", annotations=dict(readOnlyHint=True, openWorldHint=False),
         description="Send short questions directly. Wait for all addressed agents, then receive one complete result. Prefix a question with A02-17: to ask only that agent.",
         inputSchema=dict(type="object", required=["questions"], properties=dict(
             questions=dict(type="array", items=dict(type="string"), minItems=1, description="One or more complete questions, in any language."),
             folders=dict(type="string", description="Only the subagents of these folders: names or numbers from \"contents\", separated by commas. Empty = the whole project."),
             wide=dict(type="boolean", description="Default false. Retry all unclear and unconfirmed replies, including spreadsheet programs. Use only for exhaustive checks. For one relevant source, ask its agent by ID instead."),
             fresh=dict(type="boolean", description="Ask a single subagent again instead of getting its recorded answer."),
             load=dict(type="boolean", description="Only after the user has agreed to the price that this tool named: load the subagents that are not loaded.")))),
    dict(name="contents", _meta=ALWAYS, title="Contents of the project", annotations=dict(readOnlyHint=True, openWorldHint=False),
         description="What the project consists of: without a folder its folders with the number of documents, with a folder the list of the documents in it and the subagent that holds each. The equivalent of listing a directory.",
         inputSchema=dict(type="object", properties=dict(folder=dict(type="string", description="Part of a folder's path, or its number such as A02."))))]

SEND, SAID, PREPARED = threading.Lock(), threading.local(), threading.Lock()


def send(**x):
    with SEND:
        OUTPUT.write(json.dumps(dict(jsonrpc="2.0", **x), ensure_ascii=False) + "\n")
        OUTPUT.flush()


def say(*x, sep=" ", end="\n", file=None, flush=False):
    """print() of agents.py: what is said while a question is worked on is the answer to that question."""
    if file is None and getattr(SAID, "text", None) is not None:
        SAID.text.append(sep.join(map(str, x)) + end)
    else:
        print(*x, sep=sep, end=end, file=file or sys.stdout, flush=flush)


def program():
    """agents.py, loaded with the first use, so that the agent gets its list of tools at once."""
    with PREPARED:
        if "agents" not in sys.modules:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import agents
            agents.print = say
            agents.WORDS.update(one='a question that begins with its name, "A..-..: question"', wide='add "wide": true', load='the same call with "load": true', some='with "folders"')
            agents.CODE_NOW = agents.keeper()
        return sys.modules["agents"]


def ask(questions, folders="", wide=False, fresh=False, load=False):
    a = program()
    questions = [q.strip() for q in ([questions] if isinstance(questions, str) else questions) if q.strip()]
    if not questions:
        raise ValueError("no question")
    a.ready()
    SAID.text = []
    a.questions(questions, folders or "", fresh, wide, load)
    return "".join(SAID.text).strip()


def contents(folder=""):
    a = program()
    a.ready()
    if not folder:
        return (a.HERE / "OVERVIEW.md").read_text(encoding="utf8")
    rows = {}
    for p in a.read_map():
        for d in p["docs"]:
            if folder.lower() in os.path.dirname(d["path"]).lower() or folder.upper() in (p["id"], p["id"].split("-")[0]):
                rows.setdefault((d["path"], d["doc"]), []).append(p["id"] + ("" if d["whole"] else f" p.{d['p1']}-{d['p2']}"))
    lines = [f"#{n} {path} | {', '.join(who)}" for (path, n), who in sorted(rows.items())]
    return "\n".join(lines[:600] + ([f"... {len(lines) - 600} more: name a folder below it"] if len(lines) > 600 else [])) or f"No folder is called {folder!r}.\n\n" + (a.HERE / "OVERVIEW.md").read_text(encoding="utf8")


def work(n, name, given, token):
    over = threading.Event()

    begun, progress_lock = time.monotonic(), threading.Lock()

    def progress(message):
        with progress_lock:
            if not over.is_set():
                send(method="notifications/progress", params=dict(progressToken=token, progress=time.monotonic()-begun, message=message))

    def beat():
        """The agent that waits hears every few seconds that work goes on: some give up on a silent tool after a minute."""
        while not over.wait(3):
            a = sys.modules.get("agents")
            s = getattr(a, "STATE", {}) if a else {}
            progress(f"{s.get('sent', 0) - s.get('back', 0)} subagents are working")
    if token is not None:
        threading.Thread(target=beat, daemon=True).start()
    try:
        a = program()
        if a.keeper() != a.CODE_NOW:
            raise RuntimeError("the program or its config.json has changed: reconnect this tool (in Claude Code /mcp) or open a new chat")
        if name == "ask":
            text = ask(**given)
        else:
            text = contents(**given)
        bad = False
    except (Exception, SystemExit) as x:
        text, bad = f"{'' if isinstance(x, SystemExit) else type(x).__name__ + ': '}{x}", True
    finally:
        over.set()
        SAID.text = None
    send(id=n, result=dict(content=[dict(type="text", text=text)], isError=bad))


def early():
    """Everything that needs no model is done while the user is still writing the first question."""
    try:
        a = program()
        a.ready()
        a.prepare()
    except (Exception, SystemExit) as x:  # the first question says it again, to the agent
        print("not prepared:", x, file=sys.stderr)


def main():
    threading.Thread(target=early, daemon=True).start()
    for line in INPUT:
        try:
            m = json.loads(line)
        except ValueError:
            continue
        n, what, p = m.get("id"), m.get("method"), m.get("params") or {}
        if n is None or what is None:  # a notification or a reply: nothing to answer
            continue
        if what == "initialize":
            send(id=n, result=dict(protocolVersion=p.get("protocolVersion", "2025-06-18"), capabilities=dict(tools={}), serverInfo=dict(name="extended-context", title="Extended Context", version="1.0.0"), instructions=ABOUT))
        elif what == "ping":
            send(id=n, result={})
        elif what == "tools/list":
            send(id=n, result=dict(tools=TOOLS))
        elif what == "tools/call" and p.get("name") in ("ask", "contents"):
            threading.Thread(target=work, args=(n, p["name"], p.get("arguments") or {}, (p.get("_meta") or {}).get("progressToken")), daemon=True).start()
        else:
            send(id=n, error=dict(code=-32601 if what != "tools/call" else -32602, message=f"unknown: {p.get('name') or what}"))


if __name__ == "__main__":
    main()
