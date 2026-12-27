import argparse
import logging
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from app.factory import AgentFactory


def show_chat(resp) -> None:
    repos = ", ".join(resp.route.repos) or "nobody"
    print(f"\n[routed to: {repos} | method: {resp.route.method} | reason: {resp.route.reason}]\n")
    print(resp.answer)
    print()


def chat_loop(master) -> None:
    print("CodeSentinel chat. Type 'exit' to quit.")
    while True:
        try:
            question = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if question.lower() in {"exit", "quit"}:
            break
        if question:
            show_chat(master.chat(question))


def main() -> None:
    parser = argparse.ArgumentParser(description="CodeSentinel CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("sync", help="full hash-compare sync (first run / repair)")
    p.add_argument("repo", nargs="?")

    sub.add_parser("refresh", help="cheap check, sync only repos with new commits")
    sub.add_parser("agents", help="list registered sub agents")
    sub.add_parser("status", help="memory status of all agents")

    p = sub.add_parser("chat", help="ask the master agent (no question = interactive)")
    p.add_argument("question", nargs="?")

    p = sub.add_parser("ask", help="ask one specific repo agent directly")
    p.add_argument("repo")
    p.add_argument("question")

    p = sub.add_parser("analyze", help="analyze an error log (file path, or - for stdin)")
    p.add_argument("repo")
    p.add_argument("log_file")

    p = sub.add_parser("reindex", help="delete the memory of a repo (or all) and rebuild it")
    p.add_argument("repo", nargs="?")

    p = sub.add_parser("context", help="show the exact code the agent sends to the LLM")
    p.add_argument("repo")
    p.add_argument("question")

    p = sub.add_parser("logs", help="read Kubernetes logs and list detected errors (no LLM)")
    p.add_argument("--minutes", type=int, default=None)

    p = sub.add_parser("monitor", help="detect errors and get a fix recommendation for each")
    p.add_argument("--minutes", type=int, default=None)

    # Phase 6
    p = sub.add_parser("trace", help="show who calls a method (backward BFS across all repos)")
    p.add_argument("method", help="methodName  OR  ClassName#methodName  OR  repo::ClassName#methodName")
    p.add_argument("--fmt", choices=["markdown", "mermaid"], default="markdown")

    sub.add_parser("graph", help="show call-graph statistics and cross-service links")

    p = sub.add_parser("route", help="show which repo(s) would answer a question, and why")
    p.add_argument("question")

    p = sub.add_parser("serve", help="start the FastAPI dashboard and 2-minute K8s cron monitor")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)

    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if args.cmd == "serve":
        import uvicorn
        uvicorn.run("app.server:create_app", factory=True, host=args.host, port=args.port, log_level="info")
        return

    master = AgentFactory().build_master()
    registry = master.registry

    def get(name: str):
        try:
            return registry.get(name)
        except KeyError as exc:
            sys.exit(str(exc))

    if args.cmd == "sync":
        for agent in ([get(args.repo)] if args.repo else registry):
            print(agent.sync())

    elif args.cmd == "refresh":
        for o in master.refresh_memory():
            print(o.repo, "->", o.status, o.result or o.error or "")

    elif args.cmd == "agents":
        for name, desc in registry.catalog():
            print(f"{name}: {desc}")

    elif args.cmd == "status":
        for s in master.status():
            print(s)

    elif args.cmd == "chat":
        show_chat(master.chat(args.question)) if args.question else chat_loop(master)

    elif args.cmd == "ask":
        print(get(args.repo).ask(args.question))

    elif args.cmd == "analyze":
        text = sys.stdin.read() if args.log_file == "-" else open(args.log_file, encoding="utf-8").read()
        print(master.analyze_error(args.repo, text).model_dump_json(indent=2))

    elif args.cmd == "reindex":
        for agent in ([get(args.repo)] if args.repo else registry):
            print(agent.reindex())

    elif args.cmd == "context":
        print(get(args.repo).debug_context(args.question))

    elif args.cmd == "logs":
        errors = master.scan_logs(args.minutes)
        if not errors:
            print("No errors found in the time window.")
        for e in errors:
            print(f"[{e.count}x] {e.exception or 'ERROR'} | label={e.repo_label or '-'} | "
                  f"pods={','.join(e.pods)} | image={e.image} | fp={e.fingerprint}")
            print(f"      top frame: {e.top_frame or 'n/a'} | last seen: {e.last_seen}")

    elif args.cmd == "monitor":
        reports = master.check_logs(args.minutes)
        if not reports:
            print("No errors found in the time window.")
        for r in reports:
            e = r.error
            print(f"\n=== {e.exception or 'ERROR'} x{e.count} | repo: {r.repo or '?'} "
                  f"(via {r.route_method}) | image: {e.image}")
            if r.failure:
                print("   ", r.failure)
            if r.analysis:
                print(r.analysis.model_dump_json(indent=2))
                print(f"    memory built from commit: {r.memory_commit[:10]}")

    elif args.cmd == "trace":
        # Parse: methodName | ClassName#methodName | repo::ClassName#methodName
        raw = args.method
        repo_hint = ""
        if "::" in raw:
            repo_hint, raw = raw.split("::", 1)
        if "#" in raw:
            owner, method = raw.split("#", 1)
        else:
            owner, method = "", raw
        print(master.trace(owner, method, repo_hint, args.fmt))

    elif args.cmd == "graph":
        print(master.graph_overview())

    elif args.cmd == "route":
        d = master.route(args.question)
        print(f"repos: {', '.join(d.repos) or 'none'}\nmethod: {d.method}\nreason: {d.reason}")

    elif args.cmd == "serve":
        import uvicorn
        uvicorn.run("app.server:create_app", factory=True, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
