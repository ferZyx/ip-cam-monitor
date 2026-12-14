"""
Проба SD-карты камеры по DVRIP (только чтение): объём хранилища и список
видеофайлов за указанный период.

Запуск из корня репозитория:
  .venv/bin/python experiments/dvrip_storage_probe.py --hours 24
"""

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import server  # noqa: E402  (загружает .env и конфиг камеры)
from dvrip import DVRIPCam  # noqa: E402

DATE_FMT = "%Y-%m-%d %H:%M:%S"


def query_files(cam: DVRIPCam, begin: datetime, end: datetime, file_type: str) -> list[dict]:
    """Возвращает все файлы за период, листая OPFileQuery страницами (камера отдаёт ≤64 за раз)."""
    files: list[dict] = []
    cursor = begin
    while cursor < end:
        data = cam.send(
            1440,
            {
                "Name": "OPFileQuery",
                "OPFileQuery": {
                    "BeginTime": cursor.strftime(DATE_FMT),
                    "EndTime": end.strftime(DATE_FMT),
                    "Channel": 0,
                    "DriverTypeMask": "0x0000FFFF",
                    "Event": "*",
                    "StreamType": "0x00000000",
                    "Type": file_type,
                },
                "SessionID": "0x%08X" % cam.session,
            },
        )
        page = data.get("OPFileQuery") if isinstance(data, dict) else None
        if not page:
            if not files:
                print(f"OPFileQuery ответ: Ret={data.get('Ret') if isinstance(data, dict) else data}")
            break
        files.extend(page)
        # Следующая страница начинается сразу после конца последнего файла
        last_end = datetime.strptime(page[-1]["EndTime"], DATE_FMT)
        if len(page) < 64 or last_end <= cursor:
            break
        cursor = last_end + timedelta(seconds=1)
    return files


def main() -> None:
    """Логинится в камеру, печатает сведения о хранилище и записях за период."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--hours", type=float, default=24)
    args = parser.parse_args()

    ip = server.discover_camera()
    if not ip:
        sys.exit("Камера не найдена")
    cam = DVRIPCam(ip, port=server.DVRIP_PORT, user=server.CAMERA_USER, password=server.CAMERA_PASS)
    if not cam.login():
        sys.exit("DVRIP логин неуспешен")
    try:
        info = cam.get_system_info()
        print("SystemInfo:", json.dumps(
            {k: info.get(k) for k in ("DeviceModel", "HardWare", "SoftWareVersion", "DigChannel", "VideoInChannel")}
            if isinstance(info, dict) else info, ensure_ascii=False))
        storage = cam.get_command("StorageInfo", 1020)
        print("StorageInfo:", json.dumps(storage, ensure_ascii=False)[:1500])

        end = datetime.now()
        begin = end - timedelta(hours=args.hours)
        for file_type in ("h264", "h265"):
            files = query_files(cam, begin, end, file_type)
            total = sum(int(f.get("FileLength", "0"), 16) for f in files)
            print(f"\n[{file_type}] файлов: {len(files)}, объём ≈ {total / 1024 / 1024:.0f} МБ")
            for f in files[:3] + (files[-3:] if len(files) > 6 else []):
                print("  ", f.get("BeginTime"), "→", f.get("EndTime"), f.get("FileName"), f.get("FileLength"))
            if files:
                covered = sum(
                    (datetime.strptime(f["EndTime"], DATE_FMT) - datetime.strptime(f["BeginTime"], DATE_FMT)).total_seconds()
                    for f in files
                )
                print(f"   покрыто записью: {covered / 3600:.1f} ч из {args.hours:.0f} ч")
    finally:
        cam.close()


if __name__ == "__main__":
    main()
