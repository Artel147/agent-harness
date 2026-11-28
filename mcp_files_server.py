#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Пример MCP-сервера для харнесса: выносит работу с файлами за пределы процесса агента.

Харнесс подключает его так:
  python harness.py --mcp "python mcp_files_server.py" "Задача..."

Сервер запускается дочерним процессом и общается с харнессом через stdin/stdout.
Схемы инструментов SDK собирает из сигнатур функций и их docstring'ов.
"""

# работаем с путями к файлам
from pathlib import Path

# в SDK 1.x класс сервера назывался FastMCP, в 2.x его переименовали в MCPServer
try:
    # SDK 2.x
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:
    # SDK 1.x
    from mcp.server.fastmcp import FastMCP

# папка, которую сервер отдаёт агенту (та же, что и у харнесса)
WORKDIR = Path(__file__).parent / "demo_repo"

# создаём сервер с именем files
server = FastMCP("files")


# инструмент: список Python-файлов в репозитории
@server.tool()
def list_files() -> str:
    """Показывает все .py-файлы репозитория."""
    # собираем относительные пути через перенос строки
    return "\n".join(str(p.relative_to(WORKDIR)) for p in sorted(WORKDIR.rglob("*.py")))


# инструмент: прочитать файл
@server.tool()
def read_file(path: str) -> str:
    """Читает файл целиком. path -- путь от корня репозитория."""
    # собираем полный путь и проверяем, что он внутри папки
    full = (WORKDIR / path).resolve()
    if not full.is_relative_to(WORKDIR.resolve()):
        raise PermissionError("доступ за пределы репозитория запрещён")
    return full.read_text(encoding="utf-8")


# инструмент: статистика репозитория -- то, чего в локальных инструментах нет
@server.tool()
def repo_stats() -> str:
    """Возвращает число файлов и суммарное количество строк в репозитории."""
    files = sorted(WORKDIR.rglob("*.py"))
    lines = sum(len(f.read_text(encoding="utf-8").splitlines()) for f in files)
    return f"файлов: {len(files)}, строк всего: {lines}"


# запускаем сервер по stdio, только если файл вызван напрямую
if __name__ == "__main__":
    server.run()
