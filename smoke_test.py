#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Офлайн-проверка харнесса без вызова API: песочница, инструменты, политики
доступа, пресеты, лог сессии и (если установлен пакет mcp) схемы MCP-сервера.

  python smoke_test.py
"""

# временная папка для лога сессии, чтобы не трогать настоящий
import tempfile
# путь к текущему интерпретатору: MCP-сервер запускаем тем же Python
import sys
# работаем с путями
from pathlib import Path

# подменяем файлы логов до вызовов функций, которые ими пользуются
import harness

_tmp = Path(tempfile.mkdtemp())
harness.SESSION_FILE = _tmp / "session.jsonl"
harness.TRACE_FILE = _tmp / "trace.jsonl"

failed = 0


# маленький помощник: считает проваленные проверки
def check(name, condition):
    global failed
    status = "ok" if condition else "FAIL"
    if not condition:
        failed += 1
    print(f"[{status}] {name}")


# --- песочница ---
check("safe_path пропускает файл внутри WORKDIR",
      harness.safe_path("discount.py") == harness.WORKDIR / "discount.py")

try:
    harness.safe_path("../../etc/passwd")
    check("safe_path блокирует выход наружу", False)
except PermissionError:
    check("safe_path блокирует выход наружу", True)

# --- реестр инструментов ---
check("реестр собрал все локальные инструменты",
      {"list_files", "read_file", "write_file", "edit_file", "run_tests", "search_code"}
      <= set(harness.TOOL_FUNCTIONS))
check("схем и функций поровну", len(harness.TOOL_SCHEMAS) == len(harness.TOOL_FUNCTIONS))

# --- инструменты ---
check("list_files видит файлы demo_repo",
      "discount.py" in harness.list_files() and "test_discount.py" in harness.list_files())

check("read_file читает исходник", "apply_discount" in harness.read_file("discount.py"))

check("search_code находит функцию", "discount.py:2" in harness.search_code("def apply_discount"))

# состояние тестов зависит от того, чинил ли агент репозиторий,
# поэтому проверяем сам факт запуска pytest и формат вывода
check("run_tests запускает pytest", harness.run_tests().startswith("exit code: "))

# --- edit_file на самодостаточной копии (не зависит от содержимого demo_repo) ---
copy = harness.WORKDIR / "edit_copy.py"
copy.write_text("value = 1\n", encoding="utf-8")
check("edit_file делает замену",
      harness.edit_file("edit_copy.py", "value = 1", "value = 2").startswith("файл"))
check("edit_file записал результат", copy.read_text(encoding="utf-8") == "value = 2\n")
copy.unlink()

# --- политики доступа (идея DSH: approval отдельным слоем) ---
harness.PERMISSION = "read-only"
try:
    harness.policy_check("write_file", {"path": "discount.py", "content": "x"})
    check("read-only запрещает запись", False)
except PermissionError:
    check("read-only запрещает запись", True)

harness.PERMISSION = "workspace-write"
try:
    harness.policy_check("edit_file", {"path": "test_discount.py", "old": "a", "new": "b"})
    check("workspace-write защищает тесты", False)
except PermissionError:
    check("workspace-write защищает тесты", True)

harness.policy_check("write_file", {"path": "discount.py", "content": "x"})
check("workspace-write разрешает код", True)

harness.PERMISSION = "danger-full-access"
harness.policy_check("edit_file", {"path": "test_discount.py", "old": "a", "new": "b"})
check("danger-full-access без ограничений", True)
harness.PERMISSION = "workspace-write"

# --- пресеты агента (идея DSH: agent presets) ---
standard_names = {s["function"]["name"] for s in harness.tools_for_preset("standard")}
minimal_names = {s["function"]["name"] for s in harness.tools_for_preset("minimal")}
check("standard видит все инструменты", standard_names == set(harness.TOOL_FUNCTIONS))
check("minimal только читает", minimal_names == {"list_files", "read_file", "search_code"})
try:
    harness.tools_for_preset("несуществующий")
    check("неизвестный пресет отклоняется", False)
except ValueError:
    check("неизвестный пресет отклоняется", True)

# --- лог сессии (идея DSH: append-only event log) ---
check("сессии пока нет", harness.load_session() is None)

harness.log_message({"role": "system", "content": "промт"})
harness.log_message({"role": "user", "content": "задача"})
harness.log_state(tokens_used=123, attempt=2)
harness.log_message({"role": "assistant", "content": "ответ"})
harness.log_state(tokens_used=456, attempt=2)

state = harness.load_session()
check("история пересобирается из журнала",
      state["messages"] == [
          {"role": "system", "content": "промт"},
          {"role": "user", "content": "задача"},
          {"role": "assistant", "content": "ответ"},
      ])
check("состояние берётся последнее",
      state["tokens_used"] == 456 and state["attempt"] == 2)

archive = harness.archive_session()
check("решенная сессия архивируется",
      archive is not None and archive.exists() and harness.load_session() is None)

# --- компакция контекста ---
check("estimate_tokens считает размер",
      harness.estimate_tokens([{"role": "user", "content": "x" * 400}]) >= 100)

# собираем историю: голова, середина, хвост, где хвост начинается с ответа инструмента
messages = [{"role": "system", "content": "промт"}, {"role": "user", "content": "задача"}]
for i in range(20):
    messages.append({"role": "assistant", "content": f"шаг {i}",
                     "tool_calls": [{"id": f"c{i}", "function": {"name": "f", "arguments": "{}"}}]})
    messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": f"результат {i}"})
before = len(messages)
# пересказчик подменяем, чтобы не ходить в API; keep_last нечётный,
# чтобы хвост начинался с ответа инструмента и проверить сдвиг границы
compacted = harness.compact(messages, keep_last=5, summarize=lambda text: "СВОДКА")
check("компакция сохраняет голову", compacted[:2] == messages[:2])
check("компакция вставляет сводку",
      compacted[2]["role"] == "user" and "СВОДКА" in compacted[2]["content"])
check("компакция сокращает историю", len(compacted) < before)
check("хвост не начинается с осиротевшего tool", compacted[3]["role"] != "tool")
check("компакция без середины ничего не меняет",
      harness.compact(messages[:5], keep_last=5, summarize=lambda t: "x") == messages[:5])

# событие compact в журнале: resume должен подхватить сжатую историю
harness.log_message({"role": "user", "content": "старое"})
harness.log_event("compact", messages=[{"role": "user", "content": "сжатое"}])
check("resume подхватывает сжатую историю",
      harness.load_session()["messages"] == [{"role": "user", "content": "сжатое"}])
harness.archive_session()

# --- субагент ---
check("delegate зарегистрирован", "delegate" in harness.TOOL_FUNCTIONS)
check("minimal не видит delegate",
      "delegate" not in {s["function"]["name"] for s in harness.tools_for_preset("minimal")})
harness.CURRENT_TOOLS[:] = harness.TOOL_SCHEMAS
sub_tools = [s for s in harness.CURRENT_TOOLS if s["function"]["name"] != "delegate"]
check("субагент не наследует delegate (рекурсия запрещена)",
      "delegate" not in {s["function"]["name"] for s in sub_tools}
      and len(sub_tools) == len(harness.TOOL_SCHEMAS) - 1)

# --- MCP: только если SDK установлен ---
try:
    import mcp  # noqa: F401
    server = harness.WORKDIR.parent / "mcp_files_server.py"
    client = harness.MCPClient(sys.executable, [str(server)])
    names = [s["function"]["name"] for s in client.schemas]
    check("MCP-сервер отдал инструменты", "mcp__read_file" in names and "mcp__repo_stats" in names)
    result = harness.TOOL_FUNCTIONS["mcp__repo_stats"]()
    check("вызов MCP-инструмента работает", "файлов:" in result)
    client.close()
except ImportError:
    print("[skip] пакет mcp не установлен, проверка MCP пропущена")

print(f"\n{'все проверки прошли' if failed == 0 else f'провалено: {failed}'}")
raise SystemExit(0 if failed == 0 else 1)
