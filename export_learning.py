#!/usr/bin/env python3
"""Read the same learning archive as /export_learning, without running Telegram."""
import argparse
from datetime import datetime, timezone
from pathlib import Path

from goydik.adapters.training import TrainingStore
from goydik.application.export import export_parts
from goydik.application.ports import StorageError
from goydik.config import read_env, store_from_env


def main():
    parser = argparse.ArgumentParser(description="Выгрузить ответы Гойдика с реакциями из Turso или SQLite.")
    parser.add_argument("--format", choices=("csv", "jsonl"), default="csv")
    parser.add_argument("--days", type=int, default=0, help="Сколько последних суток выгрузить. 0 — все.")
    parser.add_argument("--rated", action="store_true", help="Только ответы с реакциями")
    parser.add_argument("--chat", type=int, help="ID группы")
    parser.add_argument("--output", type=Path, help="Новый файл. По умолчанию в exports/.")
    args = parser.parse_args()
    if args.days < 0 or args.days > 3650 or (args.chat is not None and args.chat >= 0):
        parser.error("Укажи от 0 до 3650 суток и отрицательный ID группы.")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    output = args.output or Path("exports") / f"goydik_learning_{stamp}.{args.format}"
    try:
        db = store_from_env(read_env())
        if db.path and not db.path.is_file():
            parser.error("База не найдена. Проверь подключение или запусти обновлённого бота.")
        parts = export_parts(TrainingStore(db), args.format, args.days, args.rated, args.chat)
        first = next(parts, None)
        if not first:
            print("Нет подходящих примеров.")
            return
        output.parent.mkdir(exist_ok=True, parents=True)
        with output.open("xb") as file:
            data, total = first
            file.write(data)
            for data, count in parts:
                # The Telegram serializer includes a header on every CSV part.
                file.write(data.partition(b"\n")[2] if args.format == "csv" else data)
                total += count
        print(f"Выгружено строк — {total}. Файл — {output}")
    except FileExistsError:
        parser.error("Файл уже существует. Выбери другое имя.")
    except (StorageError, ValueError, OSError) as exc:
        parser.error(f"Ошибка выгрузки ({type(exc).__name__}). Проверь подключение, схему базы и путь.")


if __name__ == "__main__":
    main()
