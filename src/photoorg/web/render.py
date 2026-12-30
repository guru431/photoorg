r"""Шаблоны и общий каркас ответа.

Jinja2 появился здесь не ради удобства, а потому что страниц стало не три, а
два десятка, и каждая из них теперь существует в контексте архива: заголовок,
переключатель архивов и адреса навигации одинаковы у всех и обязаны считаться
в одном месте. Разметка страницы, собранная конкатенацией в двадцати функциях,
расходится на второй неделе.

Автоэкранирование включено, и мест, где HTML вставлялся бы как есть, больше нет:
мост `legacy.html` вместе с `views.py` удалён на этапе 7 плана дашборда. Всё,
что приходит из базы, проходит через экранирование Jinja2 — забыть про него в
одном шаблоне уже нельзя.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.responses import HTMLResponse, PlainTextResponse

from .. import worklist
from ..review import format_offset

TEMPLATES = Path(__file__).parent / "templates"
STATIC = Path(__file__).parent / "static"

environment = Environment(
    loader=FileSystemLoader(TEMPLATES),
    autoescape=select_autoescape(["html"]),
)


def _share(part: int, whole: int) -> str:
    """Доля в процентах. Пустой знаменатель — «—», а не ноль процентов."""
    return f"{part / whole * 100:.0f}%" if whole else "—"


# Байты, секунды и доли показываются одинаково на всех страницах, поэтому формат
# живёт в одном месте, а не в каждом шаблоне своим `round`.
environment.filters["bytes"] = worklist.human_bytes
environment.filters["seconds"] = worklist.human_seconds
environment.filters["share"] = _share
environment.filters["offset"] = format_offset


def _face_snapshot(row) -> str:
    from ..faces.tasks import snapshot  # noqa: PLC0415 — NumPy нужен лишь лицам
    return snapshot(row)


environment.filters["face_snapshot"] = _face_snapshot
#: Доля 0..1 в проценты. Отдельно от `share`: тот считает долю из двух чисел, а
#: сюда она приходит уже посчитанной, и делить её ещё раз было бы неверно.
environment.filters["share_pct"] = lambda value: f"{(value or 0) * 100:.1f}%"

#: Иконка вкладки — `data:` URI в разметке, а не маршрут `/static/icon.svg`.
#: Статика закрыта тем же рубежом сессии, что и страницы, и на странице входа
#: ссылка заведомо не загрузилась бы, а браузер ещё и сам сходил бы за
#: `/favicon.ico` и получил форму входа. CSP это разрешает: `img-src 'self' data:`.
environment.globals["favicon"] = "data:image/svg+xml," + quote(
    (STATIC / "icon.svg").read_text(encoding="utf-8"))


class Denied(Exception):
    """Запрос отклонён: код ответа и текст. Трассировка в сокет не уходит."""

    def __init__(self, status: int, text: str) -> None:
        super().__init__(text)
        self.status = status
        self.text = text


def archive_id_of(request) -> str:
    """Какой архив открыт. У страниц рабочего пространства — архив по умолчанию.

    Своего архива у справочника людей нет, но навигация в шапке всё равно
    обязана вести в конкретный архив: ссылка `/timeline` без префикса не
    существует, и «Лента» со страницы «Люди» уводила бы в 404.
    """
    app = request.app.state.application
    archive = getattr(request.state, "archive", None)
    return archive.id if archive is not None else app.default_id


def root_of(request) -> str:
    """Префикс, под которым интерфейс виден снаружи. Пустая строка — свой корень.

    За обратным прокси приложение живёт под `/photos/`, но сам префикс прокси
    срезает: сюда запрос приходит как `/`. Значит, ни один адрес в разметке и ни
    один `Location` не может быть просто `/a/main/` — из браузера, открывшего
    `/photos/`, такая ссылка ведёт в корень чужого сайта. Проверено 2026-08-09:
    страницы отдавались верно, а любая ссылка на них уводила в заглушку adblock.
    """
    return request.scope.get("root_path", "")


def outward(request, path: str) -> str:
    """Внутренний адрес приложения — в адрес, по которому к нему обращаются."""
    return f"{root_of(request)}{path}"


def prefix_of(request) -> str:
    """Начало всех адресов текущего архива, уже с внешним префиксом."""
    return outward(request, f"/a/{archive_id_of(request)}")


STATUS_MESSAGES = {
    "face-label": "Решение о лице записано.",
    "face-defer": "Лицо отложено.",
    "event-name": "Название события сохранено.",
    "date-shift": "Сдвиг даты применён.",
    "date-revoke": "Коррекция даты отменена.",
    "date-mtime": "Даты кадров обновлены.",
    "reconcile": "Решение о сверке записано.",
}


def context(request, *, title: str, search_value: str = "") -> dict:
    """Общая часть контекста: кто мы, какой архив открыт, куда ведёт навигация."""
    app = request.app.state.application
    archive_id = archive_id_of(request)
    root = root_of(request)
    path = request.url.path
    current_path = path if root and (path == root or path.startswith(root + "/")) else root + path
    current_url = current_path + (f"?{request.url.query}" if request.url.query else "")
    return {
        "title": title,
        "archive_id": archive_id,
        # `root` нужен шаблонам для адресов рабочего пространства (`/people`,
        # `/static/…`): у них нет архива, а префикс прокси есть.
        "root": root,
        "prefix": f"{root}/a/{archive_id}",
        # Тоже с префиксом: разметка сравнивает его с `prefix ~ "/gallery"`,
        # и без префикса подсветка навигации перестала бы совпадать.
        "current_path": current_path,
        "current_url": current_url,
        "status_message": STATUS_MESSAGES.get(request.query_params.get("ok")),
        "archives": app.ordered,
        "csrf": app.session.csrf,
        "search_value": search_value,
    }


def page(request, template: str, *, title: str, status: int = 200,
         search_value: str = "", **extra) -> HTMLResponse:
    data = context(request, title=title, search_value=search_value)
    data.update(extra)
    return HTMLResponse(environment.get_template(template).render(**data),
                        status_code=status)


def message(request, *, title: str, heading: str, text: str,
            back: str | None = None, status: int = 200) -> HTMLResponse:
    """Короткий ответ вместо страницы: отказ, 404, внутренняя ошибка.

    `back` — готовый адрес, а не фрагмент: страница рабочего пространства и
    страница архива возвращают в разные места, и решать это правилом «когда
    приставлять префикс» значит ошибаться молча.
    """
    return page(request, "message.html", title=title, status=status,
                heading=heading, text=text,
                back=back or f"{prefix_of(request)}/")


def text(status: int, body: str) -> PlainTextResponse:
    return PlainTextResponse(body, status_code=status)
