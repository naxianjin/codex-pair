"""离线核对 Codex Pair 使用的接口声明。无 RPC、无账号访问、无版本放行。"""
import argparse
import hashlib
import json
from pathlib import Path


REQUESTS = {
    "initialize", "thread/read", "thread/turns/list", "thread/resume",
    "thread/start", "turn/start", "turn/interrupt", "account/read",
    "account/rateLimits/read", "hooks/list",
}
NOTIFICATIONS = {
    "thread/tokenUsage/updated", "turn/completed", "account/rateLimits/updated",
    "account/updated",
}
TERMINALS = "thread/backgroundTerminals/list"
# 只核对适配器实际引用的字段，允许 CLI 增加新字段。
FIELDS = {
    "v1/InitializeResponse": "codexHome",
    "v2/ThreadReadParams": "threadId",
    "v2/ThreadReadResponse": "thread",
    "v2/ThreadReadResponse#Thread": "id cwd ephemeral model modelProvider status path",
    "v2/ThreadTurnsListParams": "threadId cursor limit itemsView",
    "v2/ThreadTurnsListResponse": "data nextCursor",
    "v2/ThreadTurnsListResponse#ThreadTurnsListTurn": "id status items",
    "v2/ThreadResumeParams": "threadId excludeTurns",
    "v2/TurnStartParams": "threadId clientUserMessageId input",
    "v2/TurnCompletedNotification": "threadId turn",
    "v2/ThreadTokenUsageUpdatedNotification": "threadId turnId tokenUsage",
    "v2/ThreadTokenUsageUpdatedNotification#ThreadTokenUsage": "last",
    "v2/ThreadTokenUsageUpdatedNotification#TokenUsageBreakdown": "totalTokens",
    "v2/GetAccountRateLimitsResponse": "rateLimits rateLimitsByLimitId",
    "v2/HooksListParams": "threadId",
    "v2/HooksListResponse": "data",
}
RUNTIME = {
    "v2/ThreadBackgroundTerminalsListParams": "threadId cursor limit",
    "v2/ThreadBackgroundTerminalsListResponse": "data nextCursor",
    "v2/ThreadBackgroundTerminalsListResponse#ThreadBackgroundTerminal": "processId itemId",
}


def methods(schema):
    return {method for entry in schema["oneOf"]
            for method in entry["properties"]["method"]["enum"]}


def inspect_bundle(root, experimental):
    documents = {}
    hashes = {}
    gaps = []
    for name in sorted({"ClientRequest", "ServerNotification"} |
                       {key.split("#")[0] for key in (FIELDS | RUNTIME if experimental else FIELDS)}):
        try:
            raw = (root / (name + ".json")).read_bytes()
            hashes[name] = hashlib.sha256(raw).hexdigest()
            documents[name] = json.loads(raw)
        except (OSError, ValueError):
            gaps.append(name + ":missing_or_invalid")
    terminal = None
    try:
        requests = methods(documents["ClientRequest"])
        terminal = TERMINALS in requests
        gaps.extend(REQUESTS - requests)
        if experimental and not terminal:
            gaps.append(TERMINALS)
        gaps.extend(NOTIFICATIONS - methods(documents["ServerNotification"]))
        for key, fields in (FIELDS | RUNTIME if experimental else FIELDS).items():
            name, _, definition = key.partition("#")
            doc = documents[name]
            if definition:
                doc = doc["definitions"][definition]
            gaps.extend(key + "." + field for field in fields.split()
                        if field not in doc["properties"])
        views = documents["v2/ThreadTurnsListParams"]["definitions"]["TurnItemsView"]
        choices = {v for item in views["oneOf"] for v in item["enum"]}
        gaps.extend("itemsView." + v for v in {"summary", "full"} - choices)
    except (KeyError, TypeError, AttributeError):
        gaps.append("unexpected_schema_structure")
    return {"gaps": sorted(gaps), "terminal_list_declared": terminal,
            "input_sha256": hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("standard", type=Path)
    parser.add_argument("experimental", type=Path)
    args = parser.parse_args()
    if args.standard.resolve() == args.experimental.resolve():
        parser.error("标准和实验声明必须分别导出")
    results = {name: inspect_bundle(path, name == "experimental")
               for name, path in vars(args).items()}
    print(json.dumps({"declarations": results, "runtime_verified": False,
                      "formal": False}, indent=2))
    return int(any(item["gaps"] for item in results.values()))


if __name__ == "__main__":
    raise SystemExit(main())
