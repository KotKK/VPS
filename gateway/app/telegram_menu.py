"""Small state machine for the Telegram client-management menu."""

from dataclasses import dataclass
import subprocess
from urllib.parse import quote
from urllib.error import HTTPError

from gateway.app.client_routing import ClientRoutingController
from typing import Callable, Sequence

from gateway.app.exit_store import ExitRecord, ExitStatus
from gateway.app.models import validate_name


CLIENT_ROWS = [["Файл конфигурации", "QR-код"], ["Сменить VPS"], ["Назад", "Отмена"]]


@dataclass(frozen=True)
class MenuResult:
    kind: str
    client_name: str | None = None
    choices: tuple[str, ...] = ()


class TelegramMenu:
    def __init__(self) -> None:
        self.state = "idle"
        self.servers: dict[str, str] = {}
        self.selected: str | None = None

    def handle(self, text: str, clients: list[str]) -> MenuResult:
        text = text.replace("\ufe0f", "")
        if text == "Отмена":
            self.state = "idle"
            self.selected = None
            return MenuResult("cancelled")
        if text == "➕ Добавить клиента":
            self.state = "await_name"
            return MenuResult("ask_name")
        if text == "➖ Удалить клиента":
            self.state = "choose_delete"
            return MenuResult("choose_delete", choices=tuple(clients))
        if self.state == "await_name":
            try:
                name = validate_name(text)
            except ValueError:
                return MenuResult("invalid_name")
            self.state = "idle"
            return MenuResult("create", client_name=name)
        if self.state == "choose_delete" and text in clients:
            self.selected = text
            self.state = "confirm_delete"
            return MenuResult("confirm_delete", client_name=text)
        if self.state == "confirm_delete" and text == "Подтвердить" and self.selected:
            name = self.selected
            self.state = "idle"
            self.selected = None
            return MenuResult("delete", client_name=name)
        if self.state == "choose_client" and text in clients:
            self.selected = text
            self.state = "client_actions"
            return MenuResult("client_actions", client_name=text)
        if self.state == "choose_exit" and self.selected:
            if text == "Назад":
                self.state = "client_actions"
                return MenuResult("client_actions", self.selected)
            if text in self.servers:
                self.state = "client_actions"
                return MenuResult("set_exit", self.selected, (self.servers[text],))
        if self.state == "client_actions" and self.selected:
            if text == "Сменить VPS":
                self.state = "choose_exit"
                self.servers = {}
                return MenuResult("choose_exit", self.selected)
            if text == "Файл конфигурации":
                return MenuResult("download_config", client_name=self.selected)
            if text == "QR-код":
                return MenuResult("show_qr", client_name=self.selected)
            if text == "Назад":
                self.state = "choose_client"
                self.selected = None
                return MenuResult("choose_client", choices=tuple(clients))
        if text == "Клиенты":
            self.state = "choose_client"
            self.selected = None
            return MenuResult("choose_client", choices=tuple(clients))
        if text == "Статус":
            return MenuResult("status")
        if text == "Панель":
            return MenuResult("panel")
        return MenuResult("menu")


def route_menu(menu, result, state_dir, panel_post, send):
    name = result.client_name
    prefix = ""
    if result.kind == "set_exit":
        try:
            panel_post(f"/clients/{quote(name, safe='')}/exit", {"exit_id": result.choices[0]})
            prefix = "Выбор сохранён.\n"
        except HTTPError as exc:
            if exc.code != 409:
                raise
            prefix = "Клиент или VPS недоступен. Обновите список.\n"
    options, current, prefs, labels = ClientRoutingController(state_dir).choices()
    text = prefix + f"Клиент: {name}"
    if name in current or name in prefs or result.kind == "choose_exit":
        text += "\nСейчас: " + (current.get(name) or "нет доступного VPS")
        text += "\nВыбор: " + labels.get(prefs.get(name), "автоматически")
    if result.kind == "choose_exit":
        menu.servers = {label: key for key, label in options.items()}
        menu.servers["Автовыбор"] = "auto"
        send(text + "\nВыберите VPS. При сбое клиент временно перейдёт на резервный сервер.",
             [[label] for label in menu.servers] + [["Назад", "Отмена"]])
    else:
        send(text, CLIENT_ROWS)


def format_uplink_status(output: str, now: int, max_age: int = 180) -> str:
    try:
        handshake = max(int(line.split()[1]) for line in output.splitlines() if line.split())
    except (ValueError, IndexError):
        return "недоступен"
    return "доступен" if handshake > now - max_age else "недоступен"


def format_exit_statuses(
    exits: Sequence[ExitRecord],
    handshake_reader: Callable[[str], str],
    now: int,
) -> str:
    """Render every persisted exit and verify ready ones against live handshakes."""
    if not exits:
        return "Зарубежные VPS:\nнет"

    lines = ["Зарубежные VPS:"]
    for exit_node in exits:
        if exit_node.status is ExitStatus.READY:
            try:
                state = format_uplink_status(
                    handshake_reader(exit_node.interface),
                    now,
                )
            except (OSError, subprocess.SubprocessError):
                state = "недоступен"
        elif exit_node.status is ExitStatus.INSTALLING:
            state = f"устанавливается ({exit_node.stage})"
        elif exit_node.status is ExitStatus.DELETING:
            state = "удаляется"
        else:
            detail = exit_node.error or exit_node.warning or exit_node.stage
            state = f"ошибка: {detail}"
        lines.append(f"• {exit_node.name} ({exit_node.address}) — {state}")
    return "\n".join(lines)
