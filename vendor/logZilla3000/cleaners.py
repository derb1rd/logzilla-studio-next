"""
Модуль очистки логов от мусора.

Предоставляет набор фильтров и трансформаций для подготовки
сырых логов к структурированному преобразованию.
"""

import re
import csv
import io
import html
import logging
from datetime import datetime
from typing import Optional

logger = logging.getLogger(__name__)

# Строка-обёртка: одно закавыченное поле + опц. хвостовой разделитель ( "..."; ).
# Признак over-quoted/двойно-обёрнутого экспорта (вся CSV-строка взята в кавычки).
# СТРОГИЙ вариант (интерьер — только парные кавычки ""): используется для ГЕЙТА
# «файл over-quoted?» — он НЕ матчит обычный многоколоночный CSV ("a","b"), поэтому
# нормальные файлы порог не перешагивают.
_OVERQUOTE_RE = re.compile(r'^\s*"((?:[^"]|"")*)"\s*[;,\t]*\s*$')
# ТОЛЕРАНТНЫЙ вариант: первая кавычка … последняя кавычка (+опц. хвостовой
# разделитель), интерьер любой. Нужен для САМОГО снятия обёртки уже ВНУТРИ гейта:
# кривые экспорты дают НЕпарные прогоны кавычек (пустой/«;»-содержащий sql →
# :""""";"), на которых строгий паттерн срывается и строка остаётся завёрнутой,
# а csv.reader потом дробит её на col_2…col_N. Применять только когда гейт уже
# признал файл over-quoted (иначе сожрёт кавычки обычного CSV).
# Хвостовой разделитель — [;,\t]* (не ?): LogZilla-экспорт ставит несколько
# повторяющихся `;` в конце каждой строки (напр. "...";;;;;).
_OVERQUOTE_TOLERANT_RE = re.compile(r'^\s*"(.*)"\s*[;,\t]*\s*$', re.S)
_DELIMS = (",", ";", "\t", "|")
# Имя-колонка (после снятия кавычек): латиница/@/_ в начале, допускаем пробелы и
# типичную пунктуацию меток. Кириллический титул («лог первого…») сюда НЕ подходит.
_COL_NAME_RE = re.compile(r'^@?["\']?[A-Za-z_][\w .()\-/%:#@+]*["\']?$')


def _is_header_like(line: str) -> bool:
    """Строка похожа на CSV-шапку: под каким-то разделителем ≥2 непустых поля,
    и все они — имена-колонки (а не предложение/мусор)."""
    for d in _DELIMS:
        if d not in line:
            continue
        try:
            row = next(csv.reader(io.StringIO(line), delimiter=d), [])
        except csv.Error:
            continue
        cells = [c.strip() for c in row if c.strip()]
        if len(cells) >= 2 and all(_COL_NAME_RE.match(c) for c in cells):
            return True
    return False


# «Растущий» дубль-заголовок: копипаст из виртуализированного списка (веб-вьюеры
# логов с виртуальным скроллом — Kibana/OpenSearch/Grafana Explore и т.п.)
# нередко даёт на КАЖДУЮ строку-запись N подряд идущих копий собственной
# «шапки» (timestamp timestamp LEVEL), и только последняя копия несёт реальное
# содержимое (msg=...). Строение артефакта: сам по себе рендер строки при
# копировании через перекрывающиеся DOM-узлы виртуального скролла задваивает
# ещё не «доехавший» текст. Отличить от двух настоящих соседних строк просто:
# у настоящих строк между "LEVEL" одной записи и timestamp следующей всегда
# есть текст сообщения, а тут одна "шапка" идёт СРАЗУ за другой без содержимого.
#
# Ключевое отличие копий одной записи — ОДИНАКОВЫЙ timestamp: lookahead требует
# тот же (?P=ts), что и в схлопываемом прогоне. Иначе `\s+` (переходящий через
# \n) съедал НАСТОЯЩИЕ соседние строки с пустым message (heartbeat-логи вида
# «ts ts LEVEL» без текста): их шапка неотличима от артефакта, но timestamp
# у следующей записи другой — по нему и различаем.
_GROWING_DUP_RUN = re.compile(
    r"(?:(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)"
    r"\s+(?P=ts)\s+(?:DEBUG|INFO|WARN(?:ING)?|ERROR|CRITICAL|FATAL|TRACE)\s+)+"
    r"(?=(?P=ts)"
    r"\s+(?P=ts)\s+(?:DEBUG|INFO|WARN(?:ING)?|ERROR|CRITICAL|FATAL|TRACE)\s+)",
    re.IGNORECASE,
)


def repair_virtualized_list_duplication(text: str) -> str:
    """Схлопывает «растущий» дубль-заголовок (см. _GROWING_DUP_RUN) до последней,
    содержательной копии. No-op для текста без этого артефакта.
    """
    if not text:
        return text
    return _GROWING_DUP_RUN.sub("", text)


# Колонка номеров строк из копипаста веб-вьюеров/IDE: "1  payload" / "12) payload".
# ':' сознательно НЕ в классе разделителей — иначе голова "10:30:00" времени
# рисковала бы быть принятой за номер (гейт монотонности прикрывает, но ':'
# в реальных вьюерах и не встречается).
_LINE_NO_RE = re.compile(r"^(\d{1,7})[\s.)\]|]\s*")


def strip_line_number_column(text: str) -> str:
    """Снимает колонку номеров строк, добавленную копипастом из веб-вьюера/IDE.

    Гейт документ-уровня (иначе числа в начале строк — данные, а не номера):
    ≥90% непустых строк начинаются с числа ≤7 цифр, и номера идут монотонно
    с шагом 1 в ≥80% переходов. Случайные числовые головы так себя не ведут:
    epoch-таймстампы 10-значные (не матчатся), день в европейской дате и час
    времени между строками не растут на 1. No-op, если гейт не прошёл.
    """
    lines = text.split("\n")
    non_empty = [ln.strip() for ln in lines if ln.strip()]
    if len(non_empty) < 3:
        return text

    numbers = []
    matched = 0
    for ln in non_empty:
        m = _LINE_NO_RE.match(ln)
        if m:
            matched += 1
            numbers.append(int(m.group(1)))
    if matched < len(non_empty) * 0.9 or len(numbers) < 3:
        return text

    diffs = [b - a for a, b in zip(numbers, numbers[1:])]
    if any(d < 0 for d in diffs):
        return text
    if sum(1 for d in diffs if d == 1) < len(diffs) * 0.8:
        return text

    out = []
    for ln in lines:
        stripped = ln.strip()
        m = _LINE_NO_RE.match(stripped) if stripped else None
        out.append(stripped[m.end():] if m else ln)
    return "\n".join(out)


def reframe_tabular(text: str) -> str:
    """Толерантное обрамление таблицы перед детекцией/конвертацией CSV.

    1. Снятие over-quoting: если большинство строк — одно закавыченное поле
       (+ хвостовой разделитель), снимаем внешний слой кавычек (un-double `""`→`"`)
       — частый артефакт ре-сейва экспорта (вся строка обёрнута как одна ячейка).
    2. Пропуск преамбулы: отбрасываем ведущие строки без разделителя (заголовок-
       титул, комментарии, метаданные) до первой строки, похожей на CSV-шапку.

    Консервативно и идемпотентно: если признаков нет — возвращает текст как есть
    (no-op для нормальных CSV).
    """
    lines = text.split("\n")
    # Строки-комментарии (#...) — частая обвязка CSV-экспортов («# Generated by…»,
    # «# End of report»). В таблице это не данные — убираем (и ведущие, и хвостовые).
    if any(ln.lstrip().startswith("#") for ln in lines):
        stripped_lines = [ln for ln in lines if not ln.lstrip().startswith("#")]
        if len(stripped_lines) >= 2:
            lines = stripped_lines
    non_empty = [ln for ln in lines if ln.strip()]
    if len(non_empty) < 2:
        return text

    # 1. Over-quoting → снять внешний слой. Гейт — по СТРОГОМУ паттерну (не ловит
    #    обычный CSV), снятие — по ТОЛЕРАНТНОМУ (переживает непарные прогоны кавычек
    #    кривых строк, иначе они остаются завёрнутыми и рвутся на col_N).
    wrapped = sum(1 for ln in non_empty if _OVERQUOTE_RE.match(ln))
    if wrapped >= len(non_empty) * 0.6:
        out = []
        for ln in lines:
            m = _OVERQUOTE_TOLERANT_RE.match(ln) if ln.strip() else None
            out.append(m.group(1).replace('""', '"') if m else ln)
        lines = out

    # 2. Пропуск преамбулы: режем ведущие строки (титул/комментарий/метаданные)
    #    до первой ПОХОЖЕЙ НА ШАПКУ строки (≥2 имени-колонки). Если шапка на первой
    #    строке или её нет вовсе — не трогаем (no-op для обычных CSV и текста).
    hdr = next((i for i, ln in enumerate(lines) if ln.strip() and _is_header_like(ln)), None)
    if hdr and hdr > 0:
        lines = lines[hdr:]

    return "\n".join(lines)


class LogCleaner:
    """Очиститель логов от мусора и нормализатор данных."""

    # ANSI escape-последовательности (цвета, курсор и т.д.)
    ANSI_PATTERN = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]|\x1b\].*?\x07|\x1b\[.*?m")

    # HTML-теги. Требуем, чтобы тег начинался с буквы, '/', '!' или '?' —
    # иначе паттерн съедал syslog-PRI <34> (RFC5424) и угловые скобки вокруг
    # чисел/выражений в обычных логах. Реальный HTML-тег цифрой не начинается.
    HTML_TAG_PATTERN = re.compile(r"</?[a-zA-Z!?][^>]*>")

    # Дублирующиеся пробелы
    MULTIPLE_SPACES = re.compile(r" {2,}")

    # Дублирующиеся пустые строки
    MULTIPLE_NEWLINES = re.compile(r"\n{3,}")

    # Стандартные паттерны мусора
    GARBAGE_PATTERNS = [
        # Стек-трейсы Java (можно отключить)
        re.compile(r"^\s*at\s+\S+\.\S+\(.*?\)\s*$", re.MULTILINE),
        # Hex-дампы
        re.compile(r"^[0-9a-fA-F]{4,}:\s+[0-9a-fA-F ]{2,}", re.MULTILINE),
        # Строки состоящие только из спецсимволов
        re.compile(r"^[=\-_*#]{3,}\s*$", re.MULTILINE),
        # BOM-маркер
        re.compile(r"^\ufeff"),
        # Нулевые байты
        re.compile(r"\x00"),
        # Управляющие символы (кроме \n, \r, \t)
        re.compile(r"[\x01-\x08\x0b\x0c\x0e-\x1f\x7f]"),
    ]

    # Паттерны для извлечения полезных данных
    USEFUL_PATTERNS = {
        "ip_address": re.compile(
            r"\b(?:(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\.){3}"
            r"(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\b"
        ),
        "url": re.compile(
            r"https?://[^\s<>\"']+" 
        ),
        "email": re.compile(
            r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
        ),
        "timestamp_iso": re.compile(
            r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}"
            r"(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
        ),
        "timestamp_common": re.compile(
            r"\b\d{2}[/.]\d{2}[/.]\d{2,4}\s+\d{2}:\d{2}:\d{2}\b"
        ),
        "http_method": re.compile(
            r"\b(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS|CONNECT|TRACE)\b"
        ),
        "http_status": re.compile(
            r"\b(?:HTTP/[\d.]+\s+)?(\d{3})\b"
        ),
        "uuid": re.compile(
            r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}"
            r"-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
        ),
        "json_snippet": re.compile(
            r"\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}"
        ),
        "xml_snippet": re.compile(
            r"<[a-zA-Z][^>]*>.*?</[a-zA-Z]+>|<[a-zA-Z][^>]*/>"
        ),
    }

    def __init__(
        self,
        remove_ansi: bool = True,
        remove_html: bool = True,
        remove_duplicates: bool = True,
        strip_lines: bool = True,
        normalize_whitespace: bool = True,
        remove_empty_lines: bool = True,
        custom_garbage_patterns: Optional[list] = None,
        keep_patterns: Optional[list] = None,
    ):
        """
        Инициализация очистителя логов.

        Args:
            remove_ansi: Удалять ANSI escape-последовательности
            remove_html: Удалять HTML-теги
            remove_duplicates: Удалять дублирующиеся строки
            strip_lines: Удалять пробелы в начале/конце строк
            normalize_whitespace: Нормализовать пробелы
            remove_empty_lines: Удалять пустые строки
            custom_garbage_patterns: Список дополнительных regex для мусора
            keep_patterns: Список regex для строк, которые НЕ нужно удалять
        """
        self.remove_ansi = remove_ansi
        self.remove_html = remove_html
        self.remove_duplicates = remove_duplicates
        self.strip_lines = strip_lines
        self.normalize_whitespace = normalize_whitespace
        self.remove_empty_lines = remove_empty_lines
        self.custom_garbage_patterns = custom_garbage_patterns or []
        self.keep_patterns = keep_patterns or []

        # Прекомпилированные паттерны (для производительности)
        self._compiled_garbage_patterns: list[re.Pattern] = [
            re.compile(p) if isinstance(p, str) else p
            for p in self.custom_garbage_patterns
        ]
        self._compiled_keep_patterns: list[re.Pattern] = [
            re.compile(p) if isinstance(p, str) else p
            for p in self.keep_patterns
        ]

    def clean(self, raw_data: str, skip_duplicates: bool = False) -> str:
        """
        Полная очистка сырых логов.

        Args:
            raw_data: Сырые лог-данные в виде строки
            skip_duplicates: Пропустить дедупликацию, даже если
                remove_duplicates=True. Используется для CSV/TSV,
                где дубликаты строк — легитимные данные.

        Returns:
            Очищенная строка
        """
        result = raw_data

        # Удаление BOM и нулевых байтов
        result = self.GARBAGE_PATTERNS[3].sub("", result)
        result = self.GARBAGE_PATTERNS[4].sub("", result)

        # Удаление ANSI escape-последовательностей — ДО снятия управляющих
        # символов: ESC (0x1B) сам попадает в диапазон управляющих, и если убрать
        # его первым, от последовательности останется орфанный «[32m», который
        # ANSI_PATTERN уже не сматчит (нужен ведущий ESC).
        if self.remove_ansi:
            result = self.ANSI_PATTERN.sub("", result)

        # Удаление управляющих символов (кроме \n, \r, \t)
        result = self.GARBAGE_PATTERNS[5].sub("", result)

        # Удаление HTML-тегов (перед декодированием сущностей)
        if self.remove_html:
            result = self.HTML_TAG_PATTERN.sub("", result)

        # Декодирование HTML-сущностей
        result = html.unescape(result)

        # Удаление пользовательских паттернов мусора (предкомпилированные)
        for pattern in self._compiled_garbage_patterns:
            result = pattern.sub("", result)

        # Обработка построчно
        lines = result.split("\n")

        if self.strip_lines:
            lines = [line.strip() for line in lines]

        if self.remove_empty_lines:
            lines = [line for line in lines if line]

        # Дедупликация: пропускаем для CSV/TSV (дубликаты — легитимные данные)
        if self.remove_duplicates and not skip_duplicates:
            lines = self._remove_duplicate_lines(lines)

        result = "\n".join(lines)

        # Нормализация пробелов
        if self.normalize_whitespace:
            result = self.MULTIPLE_SPACES.sub(" ", result)
            result = self.MULTIPLE_NEWLINES.sub("\n\n", result)

        return result.strip()

    def clean_json_content(self, content: str) -> str:
        """Минимальная очистка для JSON/JSONL — не ломает структуру.

        Удаляет только BOM-маркер, нулевые байты и управляющие символы,
        сохраняя валидность JSON.

        Args:
            content: Строка с JSON/JSONL данными

        Returns:
            Очищенная строка с сохранённой JSON-структурой
        """
        result = self.GARBAGE_PATTERNS[3].sub("", content)   # BOM
        result = self.GARBAGE_PATTERNS[4].sub("", result)    # Нулевые байты
        result = self.GARBAGE_PATTERNS[5].sub("", result)    # Управляющие символы
        return result.strip()

    def clean_tabular(self, content: str) -> str:
        """Щадящая очистка для CSV/TSV — НЕ искажает содержимое ячеек.

        Полный clean() схлопывает двойные пробелы, делает html.unescape и
        strip строк — для встроенного в колонку JSON/дампа структур/SQL это
        тихое искажение данных. Здесь убираем только BOM, нулевые байты,
        управляющие символы и полностью пустые строки, сохраняя кавычки,
        пробелы и экранирование внутри ячеек.

        Допущение: запись = одна строка (payload не содержит сырых переводов
        строки). Для табличных экспортов Loki/k8s/JSON-in-CSV это выполняется.
        """
        result = self.GARBAGE_PATTERNS[3].sub("", content)   # BOM
        result = self.GARBAGE_PATTERNS[4].sub("", result)    # нулевые байты
        result = self.GARBAGE_PATTERNS[5].sub("", result)    # управляющие символы
        result = reframe_tabular(result)                     # снять обёртку + преамбулу
        lines = [ln for ln in result.split("\n") if ln.strip()]
        return "\n".join(lines)

    def _remove_duplicate_lines(self, lines: list) -> list:
        """Удаление дублирующихся строк с сохранением порядка.

        Keep-паттерны сохраняют ВСЕ совпадения (даже дубликаты).
        Обычные дубликаты удаляются.
        """
        seen: set[str] = set()
        result: list[str] = []
        for line in lines:
            # Проверяем, не нужно ли сохранить строку принудительно
            keep = any(p.search(line) for p in self._compiled_keep_patterns)

            if keep:
                # keep-паттерн: сохраняем все совпадения, не трогаем seen
                result.append(line)
            elif line not in seen:
                # Обычная строка: добавляем только если не было ранее
                seen.add(line)
                result.append(line)

        return result

    def extract_fields(self, text: str) -> dict:
        """
        Извлечение структурированных полей из текста лога.

        Args:
            text: Очищенный текст лога

        Returns:
            Словарь с извлечёнными полями
        """
        fields = {}

        for name, pattern in self.USEFUL_PATTERNS.items():
            matches = pattern.findall(text)
            if matches:
                # Убираем дубликаты, сохраняя порядок
                unique_matches = list(dict.fromkeys(matches))
                if len(unique_matches) == 1:
                    fields[name] = unique_matches[0]
                else:
                    fields[name] = unique_matches

        return fields

    def filter_by_level(
        self, lines: list, levels: Optional[list] = None
    ) -> list:
        """
        Фильтрация строк по уровню логирования.

        Args:
            lines: Список строк лога
            levels: Список уровней для сохранения (например ['ERROR', 'WARN'])
                    Если None — возвращаются все строки

        Returns:
            Отфильтрованный список строк
        """
        if levels is None:
            return lines

        level_pattern = re.compile(
            r"\b(" + "|".join(re.escape(l) for l in levels) + r")\b",
            re.IGNORECASE,
        )

        return [line for line in lines if level_pattern.search(line)]

    def filter_by_date_range(
        self,
        lines: list,
        start: Optional[str] = None,
        end: Optional[str] = None,
        keep_no_timestamp: bool = True,
    ) -> list:
        """
        Фильтрация строк по диапазону дат.

        Args:
            lines: Список строк лога
            start: Начальная дата в формате ISO (опционально)
            end: Конечная дата в формате ISO (опционально)
            keep_no_timestamp: Сохранять строки без распознаваемого таймстампа
                              (по умолчанию True — обратная совместимость)

        Returns:
            Отфильтрованный список строк
        """
        if start is None and end is None:
            return lines

        # Границы приводим к naive (без tzinfo): таймстампы строк парсятся strptime'ом
        # как naive, а сравнение aware и naive datetime бросает TypeError. Делаем обе
        # стороны naive, чтобы фильтр был консистентным и не падал на ISO-границе с Z.
        def _naive(s: str) -> datetime:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=None)

        start_dt = _naive(start) if start else None
        end_dt = _naive(end) if end else None

        result: list[str] = []
        for line in lines:
            # Пробуем найти timestamp в строке
            ts_match = self.USEFUL_PATTERNS["timestamp_iso"].search(line)
            if not ts_match:
                ts_match = self.USEFUL_PATTERNS["timestamp_common"].search(line)

            if not ts_match:
                # Строка без таймстампа
                if keep_no_timestamp:
                    result.append(line)
                continue

            try:
                ts_str = ts_match.group()
                # Пробуем разные форматы
                for fmt in (
                    "%Y-%m-%dT%H:%M:%S",
                    "%Y-%m-%d %H:%M:%S",
                    "%d.%m.%Y %H:%M:%S",
                    "%d/%m/%Y %H:%M:%S",
                ):
                    try:
                        line_dt = datetime.strptime(
                            ts_str.split(".")[0].split("+")[0].split("Z")[0],
                            fmt,
                        )
                        break
                    except ValueError:
                        continue
                else:
                    # Таймстамп найден, но не распознан
                    if keep_no_timestamp:
                        result.append(line)
                    continue

                if start_dt and line_dt < start_dt:
                    continue
                if end_dt and line_dt > end_dt:
                    continue

                result.append(line)

            except (ValueError, IndexError):
                if keep_no_timestamp:
                    result.append(line)

        return result
