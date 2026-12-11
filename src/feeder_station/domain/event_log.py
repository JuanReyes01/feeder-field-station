"""What each stored event means, in the operator's words."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from feeder_station.domain import payloads
from feeder_station.domain.events import (
    OPERATOR_ARM,
    OPERATOR_CANCEL_COMMAND,
    OPERATOR_CAPTURE_ACKNOWLEDGED,
    OPERATOR_CLOSE,
    OPERATOR_DISARM,
    OPERATOR_SET_CAPTURE,
    OPERATOR_SET_TARGETS,
    STATION_TIME_SYNC_WITHHELD,
    fault_detail_text,
)

KIND_MSG_TYPES: dict[str, tuple[int, ...]] = {
    "reads": (payloads.READS,),
    "captures": (payloads.CAPTURED, OPERATOR_CAPTURE_ACKNOWLEDGED),
    "commands": (
        OPERATOR_ARM,
        OPERATOR_DISARM,
        OPERATOR_SET_TARGETS,
        OPERATOR_CANCEL_COMMAND,
        OPERATOR_SET_CAPTURE,
        OPERATOR_CLOSE,
        payloads.TARGETS,
        payloads.CALIBRATION,
    ),
    "faults": (payloads.FAULT, STATION_TIME_SYNC_WITHHELD),
    "connections": (payloads.HELLO, payloads.LINK_REPORT),
}
LOGGED_MSG_TYPES: tuple[int, ...] = tuple(t for types in KIND_MSG_TYPES.values() for t in types)

# components/station_proto/station_proto.h, numbered there.
_FAULT_TEXT = {
    0: "El lector no responde",
    1: "El servo se atascó",
    2: "Falla en la memoria SD",
    3: "La trampa no tiene hora",
    4: "No alcanza el módulo de disparo",
    5: "La trampa rechazó armar",
    6: "La lista de interés es demasiado grande",
    7: "Canal de radio distinto en el disparo",
    8: "El armado expiró",
    9: "No se pudo verificar la expiración del armado",
    10: "Se reinició mientras armaba: revisa la alimentación del servo",
    11: "No se cerró: la trampa no estaba armada",
}


@dataclass(frozen=True)
class LogEntry:
    kind: str
    text: str


_CALIBRATION_REFUSAL = {
    payloads.CALIBRATION_BAD_ANGLE: "ángulo fuera de 0 a 180",
    payloads.CALIBRATION_BAD_GEOMETRY: (
        f"suelto y armado a menos de {payloads.CALIBRATION_MIN_TRAVEL_DEG}°"
    ),
    payloads.CALIBRATION_SAVE_FAILED: "no pudo escribir en su memoria",
    payloads.CALIBRATION_UNKNOWN_ACTION: "acción desconocida",
}


def calibration_refusal(result: object) -> str:
    """Why a trap refused a CALIBRATE, in the operator's words."""
    return _CALIBRATION_REFUSAL.get(result, f"código {result}") if isinstance(result, int) else ""


def _calibration_entry(fields: Mapping[str, object]) -> LogEntry | None:
    """Starting, saving and finishing; each MOVE and each report after a
    HELLO would bury them."""
    action = fields.get("action")
    result = fields.get("result")
    if action == payloads.CALIBRATE_SAVE:
        if result != payloads.CALIBRATION_OK:
            return LogEntry(
                "commands", f"La trampa no guardó la calibración: {calibration_refusal(result)}"
            )
        return LogEntry(
            "commands",
            f"Calibración guardada en la trampa: suelto {fields.get('released')}°, "
            f"armado {fields.get('armed')}°",
        )
    if result != payloads.CALIBRATION_OK:
        return None
    if action == payloads.CALIBRATE_START:
        return LogEntry("commands", "Calibración: empezó")
    if action == payloads.CALIBRATE_END:
        return LogEntry("commands", "Calibración: terminó")
    return None


def _link_entry(fields: Mapping[str, object]) -> LogEntry | None:
    """Only a change of path or of who is relayed; the periodic reports
    every 30 s say the same thing again."""
    if fields.get("reason") != payloads.LINK_CHANGED:
        return None
    rssi = fields.get("parent_rssi")
    signal = f", señal {rssi} dBm" if isinstance(rssi, int) else ""
    parent = fields.get("parent")
    if fields.get("via_relay") and isinstance(parent, int):
        text = f"Conectada por relay, a través de la trampa {parent:04X}{signal}"
    else:
        text = f"Conectada directo a la gateway{signal}"
    children = fields.get("children")
    if isinstance(children, list) and children:
        codes = ", ".join(
            f"{child[0]:04X}" for child in children if isinstance(child, list) and child
        )
        text += f" · hace relay para {codes}"
    return LogEntry("connections", text)


def _fault_text(fields: Mapping[str, object]) -> str:
    code = fields.get("code")
    base = _FAULT_TEXT.get(code, f"Fallo {code}") if isinstance(code, int) else "Fallo"
    detail = fault_detail_text(fields.get("detail"))
    return f"{base}: {detail}" if detail else base


def describe(msg_type: int, fields: Mapping[str, object], who: str) -> LogEntry | None:
    """``who`` is how the event's tag should read. ``None`` for what is not news."""
    if msg_type == payloads.READS:
        return LogEntry("reads", f"Lectura de {who}")
    if msg_type == payloads.CAPTURED:
        if fields.get("cause") == payloads.CAUSE_MANUAL:
            text = "Cerrada desde la app"
            return LogEntry("captures", f"{text}, con {who} en la antena" if who else text)
        return LogEntry("captures", f"Se soltó por {who}")
    if msg_type == OPERATOR_CAPTURE_ACKNOWLEDGED:
        result = fields.get("result")
        text = "Resultado: sin colibrí" if result == "sin_colibri" else "Resultado: capturado"
        return LogEntry("captures", text)
    if msg_type == payloads.FAULT:
        return LogEntry("faults", _fault_text(fields))
    if msg_type == STATION_TIME_SYNC_WITHHELD:
        return LogEntry("faults", "Hora no enviada: el reloj de la estación no es confiable")
    if msg_type == payloads.HELLO:
        return LogEntry(
            "connections", f"La trampa se conectó (arranque {fields.get('boot_count')})"
        )
    if msg_type == OPERATOR_ARM:
        if fields.get("pause") is False:
            return LogEntry("commands", "Activar todas: armar enviado")
        return LogEntry("commands", "Armar: enviado")
    if msg_type == OPERATOR_DISARM:
        if fields.get("test_fire"):
            return LogEntry("commands", "Disparo de prueba: enviado")
        if fields.get("pause"):
            return LogEntry("commands", "Trampas desactivadas: desarmar enviado")
        return LogEntry("commands", "Desarmar para mantenimiento: enviado")
    if msg_type == OPERATOR_SET_CAPTURE:
        capture = fields.get("capture")
        if fields.get("schedule"):
            return LogEntry("commands", "Reanudar por horario: enviado")
        text = "Reanudar captura: enviado" if capture else "Pausar captura: enviado"
        return LogEntry("commands", text + (" a todas" if fields.get("all") else ""))
    if msg_type == OPERATOR_CLOSE:
        return LogEntry("commands", "Cerrar la trampa: enviado")
    if msg_type == OPERATOR_CANCEL_COMMAND:
        return LogEntry("commands", "Comando cancelado")
    if msg_type == OPERATOR_SET_TARGETS:
        tags = fields.get("tags")
        count = len(tags) if isinstance(tags, list) else 0
        return LogEntry("commands", f"Lista de interés enviada: {count} tags")
    if msg_type == payloads.CALIBRATION:
        return _calibration_entry(fields)
    if msg_type == payloads.LINK_REPORT:
        return _link_entry(fields)
    if msg_type == payloads.TARGETS:
        return LogEntry(
            "commands", f"La trampa reportó su lista, versión {fields.get('targets_version')}"
        )
    return None
