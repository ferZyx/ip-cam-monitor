"""
Скачивание записей с SD-карты камеры по DVRIP (OPPlayBack DownloadStart).

Файлы пишутся в experiments/output/sd_records/<дата>/ потоково (не в память),
уже скачанные пропускаются — скрипт можно перезапускать. Печатает скорость.

Примеры (из корня репозитория):
  .venv/bin/python experiments/dvrip_download_day.py --hours 24 --limit 1   # замер скорости
  .venv/bin/python experiments/dvrip_download_day.py --hours 24             # сутки целиком
"""

import argparse
import json
import struct
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "experiments"))

import server  # noqa: E402  (загружает .env и конфиг камеры)
from dvrip import DVRIPCam  # noqa: E402
from dvrip_storage_probe import DATE_FMT, query_files  # noqa: E402

OUT_DIR = ROOT / "experiments" / "output" / "sd_records"
HEADER = struct.Struct("BB2xII2xHI")  # 20-байтный заголовок пакета DVRIP


def recv_exact(cam: DVRIPCam, length: int) -> bytes:
    """Читает из сокета камеры ровно length байт или бросает ошибку по таймауту."""
    buf = bytearray()
    while len(buf) < length:
        chunk = cam.socket.recv(min(length - len(buf), 1 << 20))
        if not chunk:
            raise ConnectionError("Камера закрыла соединение во время скачивания")
        buf.extend(chunk)
    return bytes(buf)


def send_packet(cam: DVRIPCam, msg: int, payload: dict) -> None:
    """Отправляет JSON-пакет DVRIP без ожидания ответа."""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    cam.socket.sendall(HEADER.pack(255, 0, cam.session, cam.packet_count, msg, len(data) + 2) + data + b"\x0a\x00")


def playback_payload(action: str, rec: dict) -> dict:
    """Формирует тело OPPlayBack для файла записи."""
    return {
        "Name": "OPPlayBack",
        "SessionID": "0x%08X" % 0,
        "OPPlayBack": {
            "Action": action,
            "Parameter": {
                "PlayMode": "ByName",
                "FileName": rec["FileName"],
                "StreamType": 0,
                "Value": 0,
                "TransMode": "TCP",
            },
            "StartTime": rec["BeginTime"],
            "EndTime": rec["EndTime"],
        },
    }


def download_record(cam: DVRIPCam, rec: dict, target: Path) -> int:
    """Скачивает один файл записи в target, возвращает число байт."""
    cam.send(1424, playback_payload("Claim", rec))
    send_packet(cam, 1420, playback_payload("DownloadStart", rec))

    tmp = target.with_suffix(target.suffix + ".part")
    total = 0
    with open(tmp, "wb") as fh:
        # Первый ответ — заголовок + первый кусок; далее куски до заголовка с длиной 0
        while True:
            _, _, _, _, msgid, length = HEADER.unpack(recv_exact(cam, HEADER.size))
            if length == 0:
                break
            data = recv_exact(cam, length)
            if msgid == 1420:
                # JSON-ответ на DownloadStart, не данные файла
                continue
            fh.write(data)
            total += length

    cam.send(1420, playback_payload("DownloadStop", rec))
    tmp.rename(target)
    return total


def connect(ip: str) -> DVRIPCam:
    """Логинится в камеру и готовит сокет к бинарной загрузке."""
    cam = DVRIPCam(ip, port=server.DVRIP_PORT, user=server.CAMERA_USER, password=server.CAMERA_PASS)
    if not cam.login():
        raise ConnectionError("DVRIP логин неуспешен")
    # Keep-alive таймер шлёт пакеты в тот же сокет и испортил бы бинарный поток
    if cam.alive:
        cam.alive.cancel()
    cam.socket.settimeout(30)
    return cam


def target_for(rec: dict) -> Path:
    """Путь локального файла для записи с SD-карты."""
    return OUT_DIR / rec["BeginTime"][:10] / (Path(rec["FileName"]).name.split("[")[0] + ".h265")


def main() -> None:
    """Скачивает записи за окно времени с SD-карты камеры, переподключаясь при сбоях связи."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--hours", type=float, default=24, help="Окно от текущего момента назад (если нет --begin)")
    parser.add_argument("--begin", help="Начало окна 'YYYY-MM-DD HH:MM:SS'")
    parser.add_argument("--end", help="Конец окна 'YYYY-MM-DD HH:MM:SS'")
    parser.add_argument("--limit", type=int, default=0, help="Скачать не больше N файлов (0 — все)")
    parser.add_argument("--shard", default="0/1", help="k/n — взять каждый n-й файл со сдвигом k (параллельные процессы)")
    parser.add_argument("--retries", type=int, default=8, help="Попыток на файл при обрывах связи")
    parser.add_argument("--reverse", action="store_true", help="Качать с конца списка (второй процесс навстречу первому)")
    args = parser.parse_args()

    ip = server.discover_camera()
    if not ip:
        sys.exit("Камера не найдена")
    cam = connect(ip)

    end = datetime.strptime(args.end, DATE_FMT) if args.end else datetime.now()
    begin = datetime.strptime(args.begin, DATE_FMT) if args.begin else end - timedelta(hours=args.hours)
    records = query_files(cam, begin, end, "h264")
    # Последний файл ещё пишется — его не трогаем
    records = [r for r in records if datetime.strptime(r["EndTime"], DATE_FMT) < datetime.now() - timedelta(minutes=1)]
    # Шардирование: несколько процессов качают разные файлы по отдельным сессиям
    shard_k, shard_n = (int(x) for x in args.shard.split("/"))
    records = [r for r in records[shard_k::shard_n] if not target_for(r).exists()]
    if args.reverse:
        records.reverse()
    if args.limit:
        records = records[: args.limit]
    print(f"К скачиванию: {len(records)} файлов", flush=True)

    started = time.monotonic()
    done_bytes = 0
    try:
        for i, rec in enumerate(records, 1):
            target = target_for(rec)
            target.parent.mkdir(parents=True, exist_ok=True)
            # Файл уже есть или его прямо сейчас качает другой процесс
            if target.exists() or target.with_suffix(target.suffix + ".part").exists():
                continue
            for attempt in range(1, args.retries + 1):
                t0 = time.monotonic()
                try:
                    size = download_record(cam, rec, target)
                    break
                except (OSError, ConnectionError, struct.error, AttributeError) as exc:
                    # AttributeError — сокет None после неудачного повторного логина
                    # Обрыв Wi-Fi камеры: выкидываем недокачанный файл, ждём и логинимся заново
                    target.with_suffix(target.suffix + ".part").unlink(missing_ok=True)
                    print(f"  {target.name}: сбой ({exc!r}), попытка {attempt}/{args.retries}", flush=True)
                    cam.close()
                    time.sleep(min(60, 10 * attempt))
                    try:
                        cam = connect(ip)
                    except Exception as login_exc:
                        print(f"  переподключение не удалось: {login_exc!r}", flush=True)
            else:
                print(f"  {target.name}: пропущен после {args.retries} попыток", flush=True)
                continue
            dt = time.monotonic() - t0
            done_bytes += size
            speed = size / dt / 1024 / 1024 if dt > 0 else 0
            avg = done_bytes / (time.monotonic() - started) / 1024 / 1024
            print(f"[{i}/{len(records)}] {target.name}: {size / 1024 / 1024:.1f} МБ за {dt:.1f} с "
                  f"({speed:.2f} МБ/с, среднее {avg:.2f} МБ/с)", flush=True)
    finally:
        cam.close()


if __name__ == "__main__":
    main()
