#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Расширенный харнесс для ИИ-агента.

Развитие учебного харнесса из статьи «Кода» (thecode.media/harness-dlya-ii-agenta/)
с идеями из архитектуры DeepSeek Harness (MIT, «Everything is a Plugin»):

  + подключение к Moonshot AI / Kimi API (OpenAI-совместимый)
  + MCP-клиент: внешние инструменты по Model Context Protocol (stdio)
  + append-only ЛОГ СЕССИИ: история пересобирается из журнала событий (из DSH),
    --resume продолжает сессию, решённая сессия архивируется для replay
  + ПОЛИТИКИ ДОСТУПА отдельным слоем до выполнения инструмента (из DSH):
    read-only / workspace-write / danger-full-access
  + ПРЕСЕТЫ АГЕНТА (из DSH): standard / minimal -- набор инструментов и промпт
  + реестр инструментов-декоратор: новый инструмент = одна функция (из DSH)
  + КОМПАКЦИЯ КОНТЕКСТА: разросшаяся середина истории пересказывается моделью,
    событие compact пишется в журнал, поэтому resume подхватывает сжатую историю
  + СУБАГЕНТ: инструмент delegate отдаёт подзадачу агенту с чистым контекстом,
    рекурсия запрещена, токены субагента идут в общий бюджет
  + токен-бюджет, ретраи с бэкоффом, трейс JSONL, приёмка тестами

Запуск:
  export MOONSHOT_API_KEY="sk-..."
  python harness.py "В репозитории падает тест. Найди причину и исправь код."
  python harness.py --resume
  python harness.py --preset minimal --permission read-only "Опиши, что делает код"
  python harness.py --mcp "python mcp_files_server.py" "Задача..."
"""

# работаем с JSON: аргументы вызовов, трейс, лог сессии
import json
# читаем ключ, модель и адрес API из переменных окружения
import os
# запускаем pytest как отдельный процесс
import subprocess
# узнаём путь к текущему интерпретатору Python
import sys
# метки времени в трейсе и паузы между повторами
import time
# аргументы командной строки
import argparse
# работаем с путями к файлам
from pathlib import Path

# клиент для любого API, совместимого с OpenAI, и ошибки, после которых можно повторить запрос
try:
    from openai import APIConnectionError, InternalServerError, OpenAI, RateLimitError
except ImportError:
    sys.exit("нужна библиотека openai: pip install -r requirements.txt")


# ----------------------------- настройки -----------------------------

# папка, за пределы которой агент не выйдет
WORKDIR = Path(os.environ.get("AGENT_WORKDIR", "demo_repo")).resolve()
# модель, которой отдаём задачу; список доступных: GET {BASE_URL}/models
MODEL = os.environ.get("MODEL", "kimi-k2")
# сколько шагов агент может сделать за один заход
MAX_STEPS = 30
# сколько шагов может сделать субагент за одну подзадачу
SUBAGENT_MAX_STEPS = 15
# сколько токенов разрешаем потратить за один заход (включая субагентов)
TOKEN_BUDGET = 300_000
# порог оценочных токенов истории, после которого запускаем компакцию
COMPACT_THRESHOLD = 60_000
# сколько свежих сообщений не трогаем при компакции
COMPACT_KEEP_LAST = 10
# сколько раз харнесс отправит агента на повторный круг после красных тестов
MAX_ATTEMPTS = 3
# сколько раз повторяем запрос, если API временно отказал
MAX_RETRIES = 5
# файл, куда пишем трейс всех событий (для наблюдения)
TRACE_FILE = Path("trace.jsonl")
# файл лога сессии (источник истины для истории и resume)
SESSION_FILE = Path("session.jsonl")
# режим доступа по умолчанию; переопределяется флагом --permission
PERMISSION = os.environ.get("AGENT_PERMISSION", "workspace-write")

# подключаемся к API: по умолчанию к Moonshot AI (Kimi)
client = OpenAI(
    # адрес сервера с моделью
    base_url=os.environ.get("BASE_URL", "https://api.moonshot.ai/v1"),
    # ключ доступа: сначала смотрим MOONSHOT_API_KEY, потом общий API_KEY
    api_key=os.environ.get("MOONSHOT_API_KEY") or os.environ.get("API_KEY", "no-key"),
)


# ----------------------------- песочница -----------------------------
# Идея из DeepSeek Harness: запрет в системном промте -- это пожелание,
# а настоящая граница должна исполняться кодом. safe_path -- такая граница.

# превращаем путь от модели в безопасный путь внутри WORKDIR
def safe_path(relative):
    # собираем полный путь и убираем из него «..»
    path = (WORKDIR / relative).resolve()
    # если путь ведёт наружу -- останавливаем вызов
    if not path.is_relative_to(WORKDIR):
        # ошибка вернётся модели как observation
        raise PermissionError(f"доступ за пределы {WORKDIR.name} запрещён")
    # возвращаем проверенный путь
    return path


# ------------------- реестр инструментов (идея DSH) -------------------
# «Всё -- плагин» в миниатюре: инструмент регистрирует себя сам декоратором,
# не нужно вручную синхронизировать список схем и словарь функций.

# схемы, которые уходят модели, и функции, которые выполняет харнесс
TOOL_SCHEMAS = []
TOOL_FUNCTIONS = {}
# инструменты текущего захода: их унаследует субагент (кроме delegate)
CURRENT_TOOLS = []
# токены, потраченные субагентами: run_agent добавляет их к своему расходу
SUBAGENT_TOKENS = {"used": 0}


# собираем JSON-схему инструмента со строковыми параметрами
def tool_schema(name, description, **params):
    # описание параметров: у каждого тип string и пояснение
    properties = {key: {"type": "string", "description": text} for key, text in params.items()}
    # схема в формате tool calling
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": list(params)},
        },
    }


# декоратор: регистрирует функцию как инструмент агента
def tool(name, description, **params):
    # возвращаем регистратор для конкретной функции
    def register(func):
        # схема уходит модели
        TOOL_SCHEMAS.append(tool_schema(name, description, **params))
        # функция выполняется харнессом
        TOOL_FUNCTIONS[name] = func
        # декоратор не меняет саму функцию
        return func
    return register


# ----------------------------- инструменты -----------------------------

# инструмент: список Python-файлов в репозитории
@tool("list_files", "Показывает все .py-файлы репозитория")
def list_files():
    # собираем относительные пути через перенос строки
    return "\n".join(str(p.relative_to(WORKDIR)) for p in sorted(WORKDIR.rglob("*.py")))


# инструмент: прочитать файл
@tool("read_file", "Читает файл целиком", path="путь к файлу от корня репозитория")
def read_file(path):
    # читаем текст файла в кодировке UTF-8
    return safe_path(path).read_text(encoding="utf-8")


# инструмент: перезаписать файл целиком
@tool("write_file", "Перезаписывает файл целиком",
      path="путь к файлу", content="новый текст файла")
def write_file(path, content):
    # записываем новый текст файла; политики доступа проверяются до вызова
    safe_path(path).write_text(content, encoding="utf-8")
    # сообщаем модели, что всё получилось
    return f"файл {path} записан ({len(content)} симв.)"


# инструмент: точечная замена в файле (экономит токены против полной перезаписи)
@tool("edit_file", "Заменяет фрагмент old на new в файле; old должен встречаться ровно один раз",
      path="путь к файлу", old="точный фрагмент для замены", new="новый фрагмент")
def edit_file(path, old, new):
    # читаем текущий текст
    file = safe_path(path)
    text = file.read_text(encoding="utf-8")
    # заменяемый фрагмент должен встречаться ровно один раз
    count = text.count(old)
    if count == 0:
        raise ValueError("фрагмент old не найден в файле")
    if count > 1:
        raise ValueError(f"фрагмент old встречается {count} раза, уточните его")
    # записываем результат замены
    file.write_text(text.replace(old, new, 1), encoding="utf-8")
    return f"файл {path}: замена выполнена"


# инструмент: запустить тесты
@tool("run_tests", "Запускает pytest и возвращает результат")
def run_tests():
    # запускаем pytest внутри репозитория с таймаутом в минуту
    result = subprocess.run(
        # команда и её аргументы
        [sys.executable, "-m", "pytest", "-q"],
        # папка, в которой запускаем
        cwd=WORKDIR,
        # перехватываем вывод
        capture_output=True,
        # получаем вывод строкой
        text=True,
        # не даём тестам зависнуть
        timeout=60,
    )
    # отдаём код выхода и хвост вывода, чтобы не забить контекст
    return f"exit code: {result.returncode}\n{result.stdout[-2000:]}"


# инструмент: поиск строки по всем .py-файлам
@tool("search_code", "Ищет строку во всех .py-файлах репозитория",
      query="строка для поиска")
def search_code(query):
    # собираем совпадения вида «файл:строка: текст»
    matches = []
    for file in sorted(WORKDIR.rglob("*.py")):
        for number, line in enumerate(file.read_text(encoding="utf-8").splitlines(), 1):
            if query in line:
                matches.append(f"{file.relative_to(WORKDIR)}:{number}: {line.strip()}")
    # ограничиваем вывод, чтобы не съесть контекст
    return "\n".join(matches[:50]) or "совпадений нет"


# --------------- политики доступа (идея DSH: approval и sandbox) ---------------
# Модель просит инструмент по имени, но запускать его напрямую не может:
# между запросом и файловой системой стоит проверка политики.
# Политика -- отдельный слой, а не проверки внутри инструментов.

# инструменты, которые меняют состояние файловой системы
WRITE_TOOLS = ("write_file", "edit_file")


# проверяем вызов до выполнения; отказ -- PermissionError с причиной для модели
def policy_check(name, args):
    # режим read-only: ничего изменять нельзя
    if PERMISSION == "read-only" and name in WRITE_TOOLS:
        raise PermissionError(f"режим read-only: инструмент {name} запрещён")
    # режим workspace-write: писать можно, но критерий приёмки не трогаем
    if PERMISSION == "workspace-write" and name in WRITE_TOOLS:
        if Path(args.get("path", "")).name.startswith("test_"):
            raise PermissionError("режим workspace-write: файлы с тестами менять запрещено")
    # режим danger-full-access: ограничений поверх safe_path нет


# ----------------- пресеты агента (идея DSH: agent presets) -----------------
# Пресет решает, какие инструменты видит модель и какой у неё промпт.
# Политика доступа -- отдельный слой (--permission), как у DSH профили и пресеты.

# системный промт по умолчанию: роль агента и правила работы
SYSTEM_PROMPT = (
    "Ты агент, который чинит Python-код в маленьком репозитории. "
    "Сначала изучи файлы, потом исправь код, потом запусти тесты. "
    "Файлы с тестами менять нельзя. Когда тесты зелёные, коротко опиши, что исправил. "
    # правило подтверждено замером: delegate экономит контекст на чтении ради выжимки,
    # но файлы, которые нужно править, родитель читает сам (нужен точный фрагмент)
    "Используй delegate только для объёмного чтения, результат которого нужен как выжимка. "
    "Файлы, которые собираешься править, читай сам, без субагента."
)

# пресеты: имя -> (инструменты или None = все, дополнение к промпту)
PRESETS = {
    # полный набор для исправления кода
    "standard": {"tools": None, "prompt_suffix": ""},
    # только чтение: изучить проект, ответить на вопрос, ничего не меняя
    "minimal": {
        "tools": ["list_files", "read_file", "search_code"],
        "prompt_suffix": " Тебе доступны только инструменты чтения, изменять файлы нельзя.",
    },
}


# отдаём схемы инструментов, разрешённых пресетом
def tools_for_preset(preset):
    # имя пресета должно быть известным
    if preset not in PRESETS:
        raise ValueError(f"неизвестный пресет {preset}, доступны: {', '.join(PRESETS)}")
    # None означает все зарегистрированные инструменты
    allowed = PRESETS[preset]["tools"]
    if allowed is None:
        return list(TOOL_SCHEMAS)
    # фильтруем схемы по именам из пресета
    return [schema for schema in TOOL_SCHEMAS if schema["function"]["name"] in allowed]


# ----------------------------- MCP-клиент -----------------------------
# Подключает внешние инструменты по Model Context Protocol.
# SDK живёт в своём цикле событий в фоновом потоке, чтобы основной код
# харнесса оставался обычным синхронным Python.

class MCPClient:
    def __init__(self, command: str, args: list[str]):
        # импортируем SDK только когда MCP реально нужен
        import asyncio
        import threading
        from contextlib import AsyncExitStack
        from concurrent.futures import Future
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        self._asyncio = asyncio
        # отдельный цикл событий для MCP
        self._loop = asyncio.new_event_loop()
        # запускаем его в фоновом потоке
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()
        # сюда попадёт список инструментов или ошибка подключения
        ready = Future()
        # сигнал «пора закрываться» для задачи жизненного цикла
        self._closed = asyncio.Event()

        # одна задача владеет соединением от открытия до закрытия:
        # anyio требует выходить из контекстов в той же задаче, где вошли
        async def lifecycle():
            try:
                # стек контекстов: процесс сервера и сессия закроются вместе
                async with AsyncExitStack() as stack:
                    # запускаем сервер дочерним процессом, общаемся через stdin/stdout
                    transport = await stack.enter_async_context(
                        stdio_client(StdioServerParameters(command=command, args=args))
                    )
                    # открываем сессию поверх транспорта
                    self._session = await stack.enter_async_context(ClientSession(*transport))
                    # рукопожатие
                    await self._session.initialize()
                    # отдаём список инструментов ждущему потоку
                    ready.set_result((await self._session.list_tools()).tools)
                    # держим соединение, пока харнесс не скажет закрыться
                    await self._closed.wait()
            except Exception as error:
                # если упали до готовности -- передаём ошибку наверх
                if not ready.done():
                    ready.set_exception(error)

        # запускаем жизненный цикл в цикле событий и ждём готовности синхронно
        self._task = asyncio.run_coroutine_threadsafe(lifecycle(), self._loop)
        tools = ready.result(timeout=30)

        # переводим схемы MCP в формат OpenAI tool calling
        self.schemas = []
        for tool_ in tools:
            # имя с префиксом, чтобы не пересечься с локальными инструментами
            name = f"mcp__{tool_.name}"
            self.schemas.append({
                "type": "function",
                "function": {
                    "name": name,
                    "description": tool_.description or "инструмент MCP-сервера",
                    # MCP уже отдаёт JSON Schema параметров
                    # (в SDK 1.x поле называлось inputSchema, в 2.x -- input_schema)
                    "parameters": getattr(tool_, "input_schema", None) or tool_.inputSchema,
                },
            })
            # запоминаем соответствие: наше имя -> имя на сервере
            TOOL_FUNCTIONS[name] = self._make_caller(tool_.name)

    # оборачиваем асинхронный вызов MCP в синхронную функцию
    def _make_caller(self, remote_name):
        def call(**kwargs):
            # отправляем вызов в цикл событий и ждём результата
            future = self._asyncio.run_coroutine_threadsafe(
                self._session.call_tool(remote_name, kwargs), self._loop
            )
            result = future.result(timeout=60)
            # склеиваем текстовые части ответа
            return "\n".join(
                part.text for part in result.content if getattr(part, "type", None) == "text"
            ) or str(result.content)
        return call

    # аккуратно закрываем сессию, процесс сервера и цикл событий
    def close(self):
        # будим задачу жизненного цикла: она сама выйдет из всех контекстов
        self._loop.call_soon_threadsafe(self._closed.set)
        # ждём, пока она дойдёт до конца
        self._task.result(timeout=10)
        # останавливаем цикл событий и его поток
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)


# ----------------------------- трейс -----------------------------

# пишем событие в трейс (журнал для наблюдения за агентом)
def trace(event, **data):
    # добавляем время и тип события
    record = {"time": time.strftime("%H:%M:%S"), "event": event, **data}
    # открываем файл трейса на дозапись
    with TRACE_FILE.open("a", encoding="utf-8") as file:
        # одна строка -- одно событие
        file.write(json.dumps(record, ensure_ascii=False) + "\n")


# ------------------- лог сессии (идея DSH: event log) -------------------
# Сессия -- это append-only журнал типизированных событий, а не массив сообщений.
# История для модели ПЕРЕСОБИРАЕТСЯ из журнала, поэтому resume, replay и
# архив траекторий получаются бесплатно. События трёх видов:
#   msg     -- сообщение для модели (system/user/assistant/tool)
#   state   -- служебное состояние: потраченные токены и номер захода
#   compact -- компакция заменила историю сжатой версией

# добавляем событие в конец журнала
def log_event(event, **data):
    # добавляем время и тип события
    record = {"time": time.strftime("%H:%M:%S"), "event": event, **data}
    # журнал только пополняется, события никогда не переписываются
    with SESSION_FILE.open("a", encoding="utf-8") as file:
        file.write(json.dumps(record, ensure_ascii=False) + "\n")


# сохраняем сообщение в журнал
def log_message(message):
    log_event("msg", data=message)


# фиксируем служебное состояние (расход токенов, номер захода)
def log_state(tokens_used, attempt):
    log_event("state", tokens_used=tokens_used, attempt=attempt)


# пересобираем историю и состояние из журнала событий
def load_session():
    # журнала нет -- сессии нет
    if not SESSION_FILE.exists():
        return None
    # собираем сообщения и последнее служебное состояние
    messages, tokens_used, attempt = [], 0, 1
    for line in SESSION_FILE.read_text(encoding="utf-8").splitlines():
        # разбираем событие
        record = json.loads(line)
        # сообщение идёт в историю для модели
        if record["event"] == "msg":
            messages.append(record["data"])
        # компакция заменяет собранную историю сжатой версией
        elif record["event"] == "compact":
            messages = record["messages"]
        # служебное состояние перезаписывается: важно последнее
        elif record["event"] == "state":
            tokens_used, attempt = record["tokens_used"], record["attempt"]
    # журнал без сообщений считаем пустым
    if not messages:
        return None
    return {"messages": messages, "tokens_used": tokens_used, "attempt": attempt}


# архивируем решённую сессию: траектория остаётся для replay и разбора
def archive_session():
    # архивируем, только если журнал есть
    if SESSION_FILE.exists():
        # имя архива с меткой времени
        archive = SESSION_FILE.with_name(f"session-{time.strftime('%Y%m%d-%H%M%S')}.jsonl")
        # переносим журнал в архив, чтобы новая задача началась с чистого лога
        SESSION_FILE.rename(archive)
        return archive
    return None


# ------------------- компакция контекста -------------------
# Когда история разрастается, середину пересказывает сама модель,
# а системный промт, задача и свежие сообщения остаются как есть.
# Событие compact пишется в журнал, поэтому --resume подхватывает
# уже сжатую историю.

# грубая оценка размера истории в токенах: ~4 символа на токен
def estimate_tokens(messages):
    return sum(len(json.dumps(message, ensure_ascii=False)) for message in messages) // 4


# пересказываем середину истории через модель; summarizer подменяем в тестах
def summarize_middle(middle, summarize=None):
    # по умолчанию пересказ делает та же модель
    if summarize is None:
        def summarize(text):
            # один запрос с историей в виде JSON
            return client.chat.completions.create(
                model=MODEL,
                messages=[{"role": "user", "content": "Перескажи кратко, что уже сделано и что выяснено:\n" + text}],
            ).choices[0].message.content
    # отдаём середину одним JSON и возвращаем пересказ
    return summarize(json.dumps(middle, ensure_ascii=False))


# сжимаем историю: голова и хвост остаются, середина становится сводкой
def compact(messages, keep_last=COMPACT_KEEP_LAST, summarize=None):
    # системный промт и задачу не трогаем
    head = messages[:2]
    # середину перескажем, свежие сообщения оставим как есть
    middle, tail = messages[2:-keep_last], messages[-keep_last:]
    # ответ инструмента нельзя отрывать от вызова, поэтому сдвигаем границу
    while tail and tail[0]["role"] == "tool":
        # переносим осиротевший ответ в пересказ
        middle.append(tail.pop(0))
    # пересказывать нечего -- возвращаем историю без изменений
    if not middle:
        return messages
    # просим модель коротко пересказать середину
    summary = summarize_middle(middle, summarize)
    # собираем новую короткую историю
    return head + [{"role": "user", "content": f"Сводка прошлых шагов: {summary}"}] + tail


# ----------------------------- ядро -----------------------------

# выполняем один вызов инструмента и возвращаем observation
def execute(call):
    # имя инструмента, которое прислала модель
    name = call.function.name
    # модель может выдумать инструмент -- подсказываем, какие есть
    if name not in TOOL_FUNCTIONS:
        return f"ошибка: инструмента {name} нет, доступны: {', '.join(TOOL_FUNCTIONS)}"
    # аргументы могут оказаться битым JSON, поэтому ловим исключения
    try:
        # разбираем аргументы из строки в словарь
        args = json.loads(call.function.arguments or "{}")
        # сначала политика доступа, потом выполнение (как конвейер у DSH)
        policy_check(name, args)
        # вызываем функцию и приводим результат к строке
        return str(TOOL_FUNCTIONS[name](**args))
    # любая ошибка становится текстом для модели
    except Exception as error:
        # тип и текст ошибки помогут модели исправиться
        return f"ошибка {type(error).__name__}: {error}"


# запрос к модели с повтором, если API временно отказал
def ask_model(messages, tools):
    # пробуем несколько раз
    for attempt in range(1, MAX_RETRIES + 1):
        # ловим только временные сбои: лимит запросов, обрыв связи, ошибку сервера
        try:
            # обычный запрос к модели со списком инструментов
            return client.chat.completions.create(model=MODEL, messages=messages, tools=tools)
        # остальные ошибки, например неверный ключ, повторять бессмысленно
        except (RateLimitError, APIConnectionError, InternalServerError) as error:
            # последняя попытка не удалась -- отдаём ошибку наверх
            if attempt == MAX_RETRIES:
                raise
            # ждём дольше с каждой попыткой: 10, 20, 40, 80 секунд
            pause = 10 * 2 ** (attempt - 1)
            # сообщаем в консоль, почему стоим
            print(f" ⏳ {type(error).__name__}, повтор через {pause} с")
            # пишем отказ в трейс
            trace("retry", attempt=attempt, error=type(error).__name__, pause=pause)
            # ждём перед новой попыткой
            time.sleep(pause)


# один заход агента: крутим цикл, пока модель зовёт инструменты
def run_agent(messages, tokens_used, attempt, tools,
              max_steps=MAX_STEPS, use_session_log=True, label="main"):
    # ограничиваем число шагов
    for step in range(1, max_steps + 1):
        # показываем номер шага и агента в консоли
        print(f"-- шаг {step} ({label}) --")
        # отправляем модели историю и список инструментов
        response = ask_model(messages, tools)
        # прибавляем токены, если провайдер их вернул
        tokens_used += response.usage.total_tokens if response.usage else 0
        # добавляем токены, которые субагенты успели потратить
        tokens_used += SUBAGENT_TOKENS["used"]
        SUBAGENT_TOKENS["used"] = 0
        # достаём ответ модели
        message = response.choices[0].message
        # инструменты не нужны -- значит, это финальный ответ
        if not message.tool_calls:
            # сохраняем ответ в истории и в журнале сессии
            final = {"role": "assistant", "content": message.content or ""}
            messages.append(final)
            if use_session_log:
                log_message(final)
            # фиксируем финал в трейсе
            trace("final", agent=label, step=step, tokens=tokens_used, text=message.content)
            # сохраняем состояние в журнал и выходим с ответом
            if use_session_log:
                log_state(tokens_used, attempt)
            return message.content, tokens_used, step
        # сохраняем в истории и журнале сам запрос на вызов инструментов
        request = {
            "role": "assistant",
            "content": message.content or "",
            "tool_calls": [call.model_dump() for call in message.tool_calls],
        }
        messages.append(request)
        if use_session_log:
            log_message(request)
        # выполняем каждый вызов по очереди
        for call in message.tool_calls:
            # печатаем, что вызвала модель, обрезая длинные аргументы
            print(f" → {call.function.name}({call.function.arguments[:80]})")
            # получаем observation
            result = execute(call)
            # печатаем начало результата в одну строку
            print(f" ← {result[:100]!r}")
            # пишем вызов в трейс целиком
            trace("tool", agent=label, step=step, name=call.function.name,
                  args=call.function.arguments, result=result)
            # возвращаем observation в историю и журнал
            observation = {"role": "tool", "tool_call_id": call.id, "content": result}
            messages.append(observation)
            if use_session_log:
                log_message(observation)
        # компакция: если история разрослась, сжимаем середину
        if estimate_tokens(messages) > COMPACT_THRESHOLD:
            # запоминаем размер до сжатия для трейса
            before = len(messages)
            # сжимаем на месте, чтобы список остался тем же объектом
            messages[:] = compact(messages)
            # фиксируем компакцию в трейсе
            trace("compact", agent=label, step=step,
                  messages_before=before, messages_after=len(messages))
            # в журнале заменяем историю сжатой, чтобы resume её подхватил
            if use_session_log:
                log_event("compact", messages=messages)
        # состояние после каждого шага: падение не сотрёт прогресс
        if use_session_log:
            log_state(tokens_used, attempt)
        # бюджет кончился -- останавливаемся
        if tokens_used > TOKEN_BUDGET:
            # фиксируем причину остановки
            trace("stop", agent=label, reason="token budget", tokens=tokens_used)
            # сообщаем об остановке
            return "остановлено: кончился бюджет токенов", tokens_used, step
    # шаги кончились раньше, чем модель закончила
    trace("stop", agent=label, reason="step limit", tokens=tokens_used)
    return "остановлено: кончились шаги", tokens_used, max_steps


# ------------------- субагент (идея DSH: subagents) -------------------
# Субагент получает подзадачу с чистым контекстом: он может прочитать
# хоть сорок файлов, а родителю вернётся только короткая выжимка.
# Рекурсия запрещена: в инструментах субагента нет delegate.

# системный промт субагента: одна подзадача, никаких вопросов
SUBAGENT_PROMPT = (
    "Ты субагент: реши одну конкретную подзадачу и верни короткую выжимку результата. "
    "Не задавай вопросов, работай с тем, что дано."
)


# инструмент: отдать подзадачу субагенту с чистым контекстом
@tool("delegate",
      "Отдаёт подзадачу субагенту с чистым контекстом и возвращает короткую выжимку. "
      "Используй для объёмных подзадач вроде прочтения многих файлов",
      task="постановка подзадачи для субагента")
def delegate(task):
    # субагент получает те же инструменты, кроме delegate: рекурсия запрещена
    sub_tools = [schema for schema in CURRENT_TOOLS if schema["function"]["name"] != "delegate"]
    # чистая история: только промт и подзадача
    sub_messages = [
        {"role": "system", "content": SUBAGENT_PROMPT},
        {"role": "user", "content": task},
    ]
    # запускаем субагента с уменьшенным лимитом шагов, без записи в журнал родителя
    answer, sub_tokens, steps = run_agent(
        sub_messages, 0, attempt=1, tools=sub_tools,
        max_steps=SUBAGENT_MAX_STEPS, use_session_log=False, label="sub",
    )
    # токены субагента пойдут в общий расход родителя на следующем шаге
    SUBAGENT_TOKENS["used"] += sub_tokens
    # фиксируем делегирование в трейсе
    trace("delegate", task=task[:200], steps=steps, tokens=sub_tokens)
    # возвращаем родителю только выжимку
    return answer or "субагент не вернул ответ"


# решаем задачу с проверкой результата
def solve(task, preset, tools, resume=False):
    # запоминаем инструменты захода: их унаследует субагент
    CURRENT_TOOLS[:] = tools
    # пробуем подняться с журнала сессии, если попросили
    state = load_session() if resume else None
    if state:
        # восстанавливаем историю, расход и номер захода
        messages, tokens_used, start_attempt = state["messages"], state["tokens_used"], state["attempt"]
        print(f"♻️  продолжаем сессию: заход {start_attempt}, токенов потрачено {tokens_used}")
    else:
        # начинаем историю с системного промта пресета и задачи
        system = SYSTEM_PROMPT + PRESETS[preset]["prompt_suffix"]
        messages = [{"role": "system", "content": system}, {"role": "user", "content": task}]
        # оба сообщения сразу попадают в журнал
        for message in messages:
            log_message(message)
        tokens_used, start_attempt = 0, 1
    # даём агенту несколько заходов (каждый заход -- «turn» в терминах DSH)
    for attempt in range(start_attempt, MAX_ATTEMPTS + 1):
        # запускаем агента
        answer, tokens_used, steps = run_agent(messages, tokens_used, attempt, tools)
        # харнесс сам запускает тесты и не верит агенту на слово
        check = run_tests()
        # зелёные тесты -- код выхода 0
        passed = check.startswith("exit code: 0")
        # пишем результат проверки в трейс
        trace("verify", attempt=attempt, steps=steps, passed=passed)
        # всё зелёное -- задача решена
        if passed:
            # показываем итог
            print(f"✅ тесты зелёные с попытки {attempt}: {answer}")
            # сессия решена: архивируем траекторию для replay
            archive = archive_session()
            if archive:
                print(f"📦 траектория сессии сохранена: {archive}")
            return True
        # показываем, что агент идёт на новый круг
        print(f"❌ попытка {attempt}: тесты красные, отправляем агента обратно")
        # отдаём агенту вывод pytest как новую вводную
        feedback = {"role": "user", "content": f"Тесты всё ещё падают:\n{check}\nНайди причину и исправь."}
        messages.append(feedback)
        log_message(feedback)
        # сохраняем состояние перед новым заходом
        log_state(tokens_used, attempt + 1)
    # попытки кончились
    print("агент не справился, нужен человек")
    return False


# ----------------------------- запуск -----------------------------

# запускаем, только если файл вызван напрямую
if __name__ == "__main__":
    # разбираем аргументы командной строки
    parser = argparse.ArgumentParser(description="Харнесс ИИ-агента с логом сессии, политиками, компакцией и MCP")
    # задача для агента
    parser.add_argument("task", nargs="?", default="В репозитории падает тест. Найди причину и исправь код.")
    # продолжить с журнала сессии
    parser.add_argument("--resume", action="store_true", help="продолжить с журнала сессии")
    # команда запуска MCP-сервера, например: --mcp "python mcp_files_server.py"
    parser.add_argument("--mcp", help="команда запуска MCP-сервера (stdio)")
    # пресет агента: какие инструменты и промпт
    parser.add_argument("--preset", choices=sorted(PRESETS), default="standard", help="пресет агента")
    # режим доступа к файловой системе
    parser.add_argument("--permission", choices=["read-only", "workspace-write", "danger-full-access"],
                        default=PERMISSION, help="режим доступа")
    args = parser.parse_args()

    # запоминаем выбранный режим доступа для policy_check
    PERMISSION = args.permission

    # по умолчанию модели доступны инструменты пресета
    tools = tools_for_preset(args.preset)
    mcp_client = None
    # подключаем MCP-сервер, если указали команду
    if args.mcp:
        # разбиваем команду на программу и аргументы
        command, *command_args = args.mcp.split()
        # подключаемся и получаем схемы внешних инструментов
        mcp_client = MCPClient(command, command_args)
        tools += mcp_client.schemas
        print(f"🔌 MCP: подключено инструментов: {len(mcp_client.schemas)}")

    try:
        # ставим задачу агенту
        solve(args.task, args.preset, tools, resume=args.resume)
    finally:
        # закрываем MCP-соединение, даже если что-то упало
        if mcp_client:
            mcp_client.close()
