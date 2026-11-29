# connectors/raw_print.py
"""Прямая печать текстовых отчётов на принтер HP по протоколу RAW (TCP 9100).

Задание отправляется без драйверов Windows: PJL-заголовок переключает
принтер в режим PCL, тело отчёта кодируется в PC-866 (кириллица),
после чего принтер получает символ выброса страницы и конец задания.
"""

import asyncio
import contextlib

# PJL-заголовок задания: имя задания и переключение на язык PCL.
_PJL_HEADER: bytes = (
    b'\x1b%-12345X@PJL JOB NAME="PrinterDoc Report"\r\n'
    b"@PJL ENTER LANGUAGE = PCL\r\n"
)

# Сброс PCL, набор символов PC-866 (кириллица) и моноширинный шрифт 10 cpi.
_PCL_SETUP: bytes = b"\x1bE\x1b(10U\x1b(s0p10h12v0s0b3T"

# Выброс страницы, сброс PCL, конец задания и выход из PJL.
_PJL_FOOTER: bytes = b"\x0c\x1bE\x1b%-12345X@PJL EOJ\r\n\x1b%-12345X"

# Сообщение об ошибке подключения к порту прямой печати.
_CONNECT_ERROR: str = (
    "Ошибка подключения к порту 9100 (проверьте статус принтера и бумагу)"
)


async def send_raw_print(
    ip: str,
    text: str,
    port: int = 9100,
    timeout: float = 3.0,
) -> tuple[bool, str]:
    """
    Отправить текстовый отчёт на прямую печать по протоколу RAW (TCP 9100)
    с PJL/PCL.

    Возвращает кортеж (успех: bool, сообщение: str).
    """
    # Приводим переводы строк к CRLF, чтобы строки не съезжали «лесенкой».
    body = text.replace("\r\n", "\n").replace("\n", "\r\n")
    payload = (
        _PJL_HEADER
        + _PCL_SETUP
        + body.encode("cp866", errors="replace")
        + _PJL_FOOTER
    )

    writer: asyncio.StreamWriter | None = None
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(ip, port), timeout=timeout
        )
        writer.write(payload)
        await writer.drain()
    except (asyncio.TimeoutError, OSError):
        return (False, _CONNECT_ERROR)
    finally:
        if writer is not None:
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()

    return (True, f"Отчёт отправлен на печать: {ip}:{port} ({len(payload)} байт)")
